"""Lesender Zugriff auf den FTPS-Server eines Bambu-Druckers (implizit, Port 990)."""

from __future__ import annotations

from collections.abc import Callable
import ftplib
import io
import ipaddress
import re
import socket
import ssl

PORT = 990
TIMEOUT = 20
KNOCK_TIMEOUT = 3
LIST_MAX = 1024 * 1024
# Ende der Datei samt Verzeichnis in einem Abruf, wie in der App
TAIL = 64 * 1024 + 22
BLOCK = 64 * 1024
# Rückfall, wenn der Drucker keine Bereichs-Abrufe kann
WHOLE_MAX = 64 * 1024 * 1024


class TooBig(Exception):
    """Die Datei ist größer als WHOLE_MAX."""


def _read(conn: ssl.SSLSocket, limit: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < limit and (data := conn.recv(min(65536, limit - got))):
        chunks.append(data)
        got += len(data)
    return b"".join(chunks)


class BambuFtps(ftplib.FTP_TLS):
    """Bambu verlangt TLS ab dem ersten Byte und dieselbe TLS-Sitzung für den Datenkanal."""

    def __init__(self, **kwargs) -> None:
        self._sock = None
        # nach einem Abbruch mitten im Transfer passen die Antworten nicht mehr, dann neu verbinden
        self.broken = False
        self._ranges = True
        self._mdtm = True
        self._whole: tuple[str, bytes] | None = None
        super().__init__(**kwargs)

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def _watch(self, call: Callable):
        # Timeout oder abgerissene Verbindung: die Sitzung ist nicht mehr zu gebrauchen
        try:
            return call()
        except (OSError, EOFError):
            self.broken = True
            raise

    def names(self, folder: str) -> list[str]:
        """Dateinamen im Ordner. Kein TLS-Abbau am Ende, daran hängen Bambu-Drucker."""

        def run() -> bytes:
            with self.transfercmd(f"NLST {folder}") as conn:
                return _read(conn, LIST_MAX)

        data = self._watch(run)
        try:
            self.voidresp()
        except ftplib.all_errors:
            self.broken = True  # die Liste ist schon da
        return [line for line in data.decode("utf-8", "replace").splitlines() if line]

    def size(self, path: str) -> int:
        size = self._watch(lambda: super(BambuFtps, self).size(path))
        if size is None:
            raise ftplib.error_proto("SIZE")
        return size

    def mdtm(self, path: str) -> str | None:
        """Änderungszeit als ISO-Text in UTC, None wenn der Drucker keine nennt."""
        if not self._mdtm:
            return None
        try:
            reply = self._watch(lambda: self.sendcmd(f"MDTM {path}"))
        except ftplib.Error as err:
            # 500/502: der Drucker kennt MDTM nicht, dann nicht mehr fragen
            self._mdtm = not str(err).startswith(("500", "502"))
            return None
        m = re.match(r"213 (\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", reply)
        return "{}-{}-{}T{}:{}:{}+00:00".format(*m.groups()) if m else None

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        """Genau length Bytes ab offset (weniger nur am Dateiende)."""
        if length <= 0:
            return b""
        if self._whole is None or self._whole[0] != path:
            if self._ranges:
                try:
                    return self._watch(lambda: self._range(path, offset, length))
                except ftplib.error_perm as err:
                    if not str(err).startswith("50"):
                        raise
                    self._ranges = False
            self._whole = (path, self._watch(lambda: self._download(path)))
        return self._whole[1][offset : offset + length]

    def _range(self, path: str, offset: int, length: int) -> bytes:
        with self.transfercmd(f"RETR {path}", rest=offset) as conn:
            data = _read(conn, length)
        # Datenkanal ist zu, ABOR sagt dem Drucker, dass er nicht weiterschicken soll.
        # Er antwortet zweimal (Abbruch des Transfers, ABOR); fehlt eine, ist die Sitzung hin.
        try:
            self.putcmd("ABOR")
            self.getmultiline()
            self.getmultiline()
        except ftplib.all_errors:
            self.broken = True
        return data

    def _download(self, path: str) -> bytes:
        with self.transfercmd(f"RETR {path}") as conn:
            data = _read(conn, WHOLE_MAX + 1)
        if len(data) > WHOLE_MAX:
            self.broken = True
            raise TooBig
        self.voidresp()
        return data

    def close_quietly(self) -> None:
        try:
            if not self.broken and self.sock is not None:
                self.quit()
        except ftplib.all_errors:
            pass  # der Drucker hat schon zugemacht
        self.close()


def lan_address(ip: str) -> bool:
    """Nur Adressen im eigenen Netz. Die Adresse nennt Spooly, der Zugangscode geht damit nie ins Internet."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False  # auch Hostnamen: nichts auflösen
    return addr.is_private and not (addr.is_loopback or addr.is_link_local or addr.is_unspecified)


def reachable(ip: str) -> bool:
    """Antwortet der Drucker auf dem FTPS-Port? Ohne Anmeldung, wie der Klopftest der App."""
    if not lan_address(ip):
        return False
    try:
        socket.create_connection((ip, PORT), timeout=KNOCK_TIMEOUT).close()
    except OSError:
        return False
    return True


def connect_printer(ip: str, code: str, certs: list[str] | None = None) -> BambuFtps:
    if not lan_address(ip):
        raise OSError("not a home network address")
    from . import tls  # tls braucht lan_address von hier

    # mit certs gilt nur das gemerkte Zertifikat des Druckers
    # shortcut: ohne certs (Drucker, deren Daten vom Server kommen) wird das Zertifikat nicht geprüft, wer im Heimnetz die Adresse übernimmt, bekäme den Code; bei Bedarf das Zertifikat beim ersten Kontakt merken und hier übergeben
    ctx = tls.kontext(certs)
    ftp = BambuFtps(context=ctx, timeout=TIMEOUT)
    try:
        ftp.connect(ip, PORT)
        ftp.login("bblp", code)
        ftp.prot_p()
        ftp.voidcmd("TYPE I")
    except Exception:
        ftp.close()
        raise
    return ftp


class RangeFile(io.RawIOBase):
    """Seekbares Dateiobjekt über Bereichs-Abrufe: zipfile holt so nur, was es liest."""

    def __init__(self, read_range: Callable[[int, int], bytes], size: int) -> None:
        self._read_range = read_range
        self._size = size
        self._pos = 0
        start = max(0, size - TAIL)
        # das Ende (Verzeichnis) bleibt im Speicher, der Rest wird blockweise geholt
        self._chunks = [(start, read_range(start, size - start))]

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._pos = max(0, (0, self._pos, self._size)[whence] + offset)
        return self._pos

    def readinto(self, buf) -> int:
        n = min(len(buf), self._size - self._pos)
        if n <= 0:
            return 0
        buf[:n] = self._get(self._pos, n)
        self._pos += n
        return n

    def _get(self, pos: int, n: int) -> bytes:
        for start, data in self._chunks:
            if start <= pos and pos + n <= start + len(data):
                return data[pos - start : pos - start + n]
        data = self._read_range(pos, min(max(n, BLOCK), self._size - pos))
        if len(data) < n:
            raise OSError("file ended early")
        self._chunks = [self._chunks[0], (pos, data)]
        return data[:n]


def open_zip(ftp, path: str) -> RangeFile:
    return RangeFile(lambda offset, length: ftp.read_range(path, offset, length), ftp.size(path))
