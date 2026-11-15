"""TLS zum Bambu-Drucker: das gemerkte Zertifikat des Druckers ist der einzige Vertrauensanker."""

from __future__ import annotations

import socket
import ssl

from .ftps import lan_address

TIMEOUT = 5


def kontext(certs: list[str] | None) -> ssl.SSLContext:
    # kein create_default_context: die Zertifikate des Systems sollen hier nie gelten
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False  # der Drucker hat nur eine Adresse, kein Namenszertifikat
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    if not certs:
        ctx.verify_mode = ssl.CERT_NONE  # nur für den ersten Kontakt und den Bestand
        return ctx
    ctx.verify_mode = ssl.CERT_REQUIRED
    # das Zertifikat des Druckers ist selbst ausgestellt und gilt ohne Kette als Anker
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    for pem in certs:
        ctx.load_verify_locations(cadata=pem)
    return ctx


def _verbinden(ip: str, port: int, ctx: ssl.SSLContext, timeout: float) -> ssl.SSLSocket:
    if not lan_address(ip):
        raise OSError("not a home network address")
    sock = socket.create_connection((ip, port), timeout=timeout)
    try:
        return ctx.wrap_socket(sock)
    except BaseException:
        sock.close()
        raise


def zertifikat(ip: str, port: int, timeout: float = TIMEOUT) -> str:
    """Das Zertifikat des Druckers als PEM. Nur der Handshake, es wird nichts gesendet."""
    with _verbinden(ip, port, kontext(None), timeout) as conn:
        der = conn.getpeercert(binary_form=True)
    if not der:
        raise OSError("no certificate")
    return ssl.DER_cert_to_PEM_cert(der)


def pruefe(ip: str, port: int, certs: list[str]) -> str:
    """Ein Handshake mit dem gemerkten Zertifikat: ok, cert (ein anderes) oder unreachable."""
    try:
        _verbinden(ip, port, kontext(certs), TIMEOUT).close()
    except ssl.SSLCertVerificationError:
        return "cert"
    except (OSError, ValueError):
        return "unreachable"
    return "ok"


def aufloesen(host: str) -> str:
    """Adresse oder Name zur Adresse. Wirft OSError, wenn es keine Adresse im Heimnetz ist."""
    host = host.strip() if isinstance(host, str) else ""
    if not host or len(host) > 253:
        raise OSError("not a home network address")
    if lan_address(host):
        return host
    try:
        treffer = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except UnicodeError:
        raise OSError("not a home network address") from None
    for *_, adresse in treffer:
        if lan_address(adresse[0]):
            return adresse[0]
    raise OSError("not a home network address")
