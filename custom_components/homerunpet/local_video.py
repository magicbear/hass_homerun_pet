"""On-demand, loopback-only LAN video producer for the VF20."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from secrets import compare_digest, token_hex
import socket
import ssl
import struct
import subprocess
from threading import BoundedSemaphore, Lock, Thread
import time
import xml.etree.ElementTree as ET

import aiohttp

from .homerun_api import HomerunAuthError

_LOGGER = logging.getLogger(__name__)


def _read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("Incomplete CAS response")
        data.extend(chunk)
    return bytes(data)


class LocalVideo:
    """Own the authorization cache and producer for one configured camera."""

    def __init__(self, loop, coordinator, serial, host, feature_code, fingerprint):
        self._loop = loop
        self._coordinator = coordinator
        self._serial = serial
        self._host = host
        self._feature_code = feature_code
        self._fingerprint = fingerprint
        self._credentials = None
        self._auth_lock = Lock()
        self._last_refresh = float("-inf")
        self._lock = Lock()
        self._stopped = False
        self._sessions = {}
        self._slots = BoundedSemaphore(2)
        path = f"/{token_hex(24)}.mkv"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == path:
                    self.connection.settimeout(10)
                    self.close_connection = True
                    producer._serve(self)
                else:
                    self.send_error(404)

        producer = self
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}{path}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    async def _metadata(self):
        coordinator = self._coordinator
        client = coordinator.client
        try:
            token = await client.async_get_ez_token()
        except HomerunAuthError:
            token = {}
        if not token.get("accessToken"):
            await coordinator._async_reauth()
            token = await client.async_get_ez_token()
        coordinator.ez_token_data = token
        session = await client._get_session()
        async with session.post(
            "https://open.ys7.com/api/device/sdk/detail",
            data={
                "accessToken": token["accessToken"], "appKey": token["ysAppKey"],
                "clientType": "13", "featureCode": self._feature_code,
                "osVersion": "Android", "sdkVersion": "v4.8.2.201803015",
                "netType": "WIFI", "appName": "Homerunpet", "deviceSerial": self._serial,
            },
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            response.raise_for_status()
            result = (await response.json(content_type=None))["result"]
        if str(result.get("code")) != "200":
            raise RuntimeError("SDK metadata request rejected")
        return token["accessToken"], result["data"]

    def _authorize(self, previous=None):
        with self._auth_lock:
            if self._stopped:
                raise RuntimeError("LAN producer stopped")
            if self._credentials is not None and self._credentials is not previous:
                return self._credentials
            if time.monotonic() - self._last_refresh < 30:
                raise RuntimeError("LAN authorization retry limit")
            self._last_refresh = time.monotonic()
            future = asyncio.run_coroutine_threadsafe(self._metadata(), self._loop)
            try:
                token, info = future.result(timeout=30)
            finally:
                future.cancel()

            root = ET.Element("Request")
            for name, value in (
                ("ClientID", token), ("Sign", self._feature_code),
                ("DevSerial", self._serial), ("ClientType", "13"),
            ):
                ET.SubElement(root, name).text = value
            body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            magic = bytes.fromhex("9ebaace9")
            frame = magic + bytes.fromhex("01000000") + struct.pack(
                ">6I", 5, 0, 0x2001, 0, len(body), 0
            ) + body + token_hex(16).encode()

            # The legacy CAS certificate is expired. Require an independently
            # configured pin and check it before sending credentials.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.set_ciphers("DEFAULT:@SECLEVEL=0")
            with socket.create_connection((info["casIp"], info["casPort"]), timeout=8) as raw:
                with context.wrap_socket(raw, server_hostname=info["casIp"]) as sock:
                    fingerprint = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
                    if not compare_digest(fingerprint, self._fingerprint):
                        raise RuntimeError("CAS certificate pin mismatch")
                    sock.sendall(frame)
                    header = _read_exact(sock, 32)
                    size = struct.unpack_from(">I", header, 24)[0]
                    if header[:4] != magic or not 0 < size < 65536:
                        raise RuntimeError("Invalid CAS response")
                    result = ET.fromstring(_read_exact(sock, size))

            session = result.find("Session")
            if result.findtext("Result") != "0" or session is None:
                raise RuntimeError("CAS authorization rejected")
            self._credentials = (session.attrib["OperationCode"], session.attrib["Key"])
            return self._credentials

    def _open(self, credentials):
        from pyezvizapi import (
            EzvizCasDeviceInfo,
            EzvizLocalAuthenticationAttrs,
            EzvizLocalPreviewRequest,
            EzvizLocalReceiverInfoAttrs,
            EzvizLocalReceiverInfoExAttrs,
            HcNetSdkLanEndpoint,
            open_local_sdk_stream,
        )

        operation, key = credentials
        with socket.socket() as reservation:
            reservation.bind(("", 0))
            port = reservation.getsockname()[1]
        endpoint = HcNetSdkLanEndpoint(
            serial=self._serial, host=self._host, command_port=9010, stream_port=9020
        )
        request = EzvizLocalPreviewRequest(
            operation_code=operation, channel=1,
            receiver_info=EzvizLocalReceiverInfoAttrs(port=port),
            receiver_info_ex=EzvizLocalReceiverInfoExAttrs(port=port),
            authentication=EzvizLocalAuthenticationAttrs(), is_encrypt="FALSE",
        )
        return open_local_sdk_stream(
            endpoint, EzvizCasDeviceInfo(self._serial, operation, key), request,
            timeout=12, command_source_port=port, preview_sequence=16,
            stream_setup_sequence=17, stream_rate=1, stream_mode=-1,
        )

    def _serve(self, handler):
        if not self._slots.acquire(blocking=False):
            handler.send_error(503)
            return
        stream = mux = feeder = None
        started = False
        try:
            from pyezvizapi import copy_local_stream_to_mpegps

            creds = self._authorize()
            for attempt in range(2):
                stream = self._open(creds)
                with self._lock:
                    if self._stopped:
                        raise RuntimeError("LAN producer stopped")
                    self._sessions[stream] = None
                try:
                    stream.start(deadline=time.monotonic() + 20)
                except Exception:
                    if attempt or self._stopped:
                        raise
                    stream.close()
                    with self._lock:
                        self._sessions.pop(stream, None)
                    stream = None
                    creds = self._authorize(previous=creds)
                else:
                    break

            with self._lock:
                if self._stopped:
                    raise RuntimeError("LAN producer stopped")
                # VF20 labels G.711 as MPEG audio. Fix the container without
                # re-encoding the HEVC video.
                mux = subprocess.Popen(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-probesize", "256000", "-analyzeduration", "1500000",
                     "-c:a", "pcm_alaw", "-i", "pipe:0",
                     "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                     "-f", "matroska", "-live", "1", "-cluster_time_limit", "200", "pipe:1"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
                self._sessions[stream] = mux

            def feed():
                try:
                    copy_local_stream_to_mpegps(stream, mux.stdin)
                except Exception as err:
                    _LOGGER.debug("LAN input ended (%s)", type(err).__name__)
                finally:
                    mux.stdin.close()

            feeder = Thread(target=feed, daemon=True)
            feeder.start()
            first_chunk = mux.stdout.read(16384)
            if not first_chunk:
                raise RuntimeError("FFmpeg did not produce a LAN stream")
            handler.send_response(200)
            handler.send_header("Content-Type", "video/x-matroska")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            started = True
            handler.wfile.write(first_chunk)
            while chunk := mux.stdout.read(16384):
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as err:
            _LOGGER.warning("VF20 LAN stream unavailable (%s)", type(err).__name__)
            if not started:
                with suppress(OSError):
                    handler.send_error(503, "Camera unavailable")
        finally:
            if mux:
                with suppress(ProcessLookupError):
                    mux.kill()
            if stream:
                with self._lock:
                    self._sessions.pop(stream, None)
                with suppress(Exception):
                    stream.close()
            if feeder:
                feeder.join(timeout=3)
            if mux:
                mux.wait()
                mux.stdout.close()
                if feeder is None:
                    mux.stdin.close()
            self._slots.release()

    def close(self):
        with self._lock:
            self._stopped = True
            sessions = list(self._sessions.items())
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        for stream, mux in sessions:
            if mux:
                with suppress(ProcessLookupError):
                    mux.kill()
            with suppress(Exception):
                stream.close()
