"""Netz zum Bambu-Drucker ohne echtes Netz: SSDP-Suche, TLS mit gemerktem Zertifikat, MQTT-Leser mit Attrappe."""

import datetime
import json
import logging
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from paho.mqtt import client as paho_client
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
import pytest

from custom_components.spooly.lokal import bambu_mqtt, bambu_suche, ftps, tls
from custom_components.spooly.lokal.bambu_mqtt import (
    CodeFalsch,
    KeineDaten,
    Leser,
    NichtErreichbar,
    ZertifikatAnders,
    einmal_lesen,
)
from custom_components.spooly.lokal.bambu_suche import lies, suche

IP = "192.168.7.23"
SERIAL = "01P00A381200321"
CODE = "83459172"
INFO = {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.08.02.00"}]}


# ── SSDP ──
def datagramm(**kopf: str | None) -> bytes:
    # Aufbau nach der Beschreibung der Bambu-Meldung, nicht von einem echten Gerät mitgeschnitten
    zeilen = {
        "HOST": "239.255.255.250:1990",
        "Server": "UPnP/1.0",
        "Location": IP,
        "NT": "urn:bambulab-com:device:3dprinter:1",
        "NTS": "ssdp:alive",
        "USN": SERIAL,
        "Cache-Control": "max-age=1800",
        "DevModel.bambu.com": "C12",
        "DevName.bambu.com": "Werkstatt P1S",
        "DevSignal.bambu.com": "-44",
        "DevConnect.bambu.com": "lan",
        "DevBind.bambu.com": "free",
        "DevVersion.bambu.com": "01.07.00.00",
    }
    for name, wert in kopf.items():
        zeilen[name.replace("_", ".") if name.endswith("bambu_com") else name] = wert
    text = "NOTIFY * HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in zeilen.items() if v is not None) + "\r\n"
    return text.encode()


def test_ssdp_datagramm_wird_gelesen() -> None:
    assert lies(datagramm()) == {
        "serial": SERIAL,
        "ip": IP,
        "model": "P1S",
        "name": "Werkstatt P1S",
        "connect": "lan",
    }


def test_ssdp_kopfzeilen_ohne_beachtung_der_schreibweise() -> None:
    text = datagramm().decode().replace("USN", "usn").replace("Location", "LOCATION").replace("DevName", "DEVNAME")
    assert lies(text.encode())["serial"] == SERIAL
    assert lies(text.replace("\r\n", "\n").encode())["name"] == "Werkstatt P1S"


@pytest.mark.parametrize("serial", ["", "1234567", "0" * 33, "01P00A38120032!", "01P00A 3812", "01P00A38ä200321", "a/../b/c/d/e"])
def test_ssdp_falsche_seriennummer(serial: str) -> None:
    assert lies(datagramm(USN=serial)) is None


@pytest.mark.parametrize("ort", ["8.8.8.8", "127.0.0.1", "169.254.1.5", "0.0.0.0", "drucker.local", "", "http://192.168.1.5/"])
def test_ssdp_nur_adressen_im_heimnetz(ort: str) -> None:
    assert lies(datagramm(Location=ort)) is None


def test_ssdp_fremdes_nt_und_fremde_meldung() -> None:
    assert lies(datagramm(NT="upnp:rootdevice")) is None
    assert lies(datagramm(NT=None)) is None
    assert lies(datagramm().replace(b"NOTIFY", b"M-SEARCH")) is None
    assert lies(b"") is None and lies(b"\xff\xfe\x00") is None


def test_ssdp_langer_name_wird_gekuerzt_und_bereinigt() -> None:
    d = lies(datagramm(**{"DevName.bambu.com": "Ä" * 300 + "\x00\x1b[31m"}))
    assert d["name"] == "Ä" * 80
    d = lies(datagramm(**{"DevName.bambu.com": "Pr\x07inter\x00 1"}))
    assert d["name"] == "Printer 1"
    assert lies(datagramm(**{"DevName.bambu.com": None}))["name"] is None


def test_ssdp_datagramm_ueber_4_kb_wird_verworfen() -> None:
    gross = datagramm() + b"X-Fuell: " + b"a" * 4096
    assert len(gross) > 4096 and lies(gross) is None
    assert lies(datagramm()[:4096]) is not None


def test_ssdp_modell_tabelle_und_unbekannter_code() -> None:
    erwartet = {
        "BL-P001": "X1 Carbon", "BL-P002": "X1", "C11": "P1P", "C12": "P1S",
        "C13": "X1E", "N1": "A1 mini", "N2S": "A1", "O1D": "H2D", "N7": "P2S",
    }  # fmt: skip
    for code, name in erwartet.items():
        assert lies(datagramm(**{"DevModel.bambu.com": code}))["model"] == name
    assert lies(datagramm(**{"DevModel.bambu.com": "ZZ9"}))["model"] == "ZZ9"
    assert lies(datagramm(**{"DevModel.bambu.com": None}))["model"] is None
    assert lies(datagramm(**{"DevConnect.bambu.com": "cloud"}))["connect"] == "cloud"
    assert lies(datagramm(**{"DevConnect.bambu.com": "x"}))["connect"] is None


class FakeUdp:
    def __init__(self, daten: list[bytes]) -> None:
        self.daten = list(daten)
        self.zu = False

    def recv(self, n: int) -> bytes:
        return self.daten.pop(0)

    def close(self) -> None:
        self.zu = True


def lauf_suche(
    monkeypatch: pytest.MonkeyPatch, socks: dict[int, FakeUdp | None], dauer: float = 6.0, eindeutig: bool = False
) -> list[dict]:
    """Suche mit gestellter Uhr (jeder Blick auf die Uhr kostet 1 s) und Attrappen statt Sockets."""
    uhr = iter(range(0, 1000))
    monkeypatch.setattr(bambu_suche, "time", SimpleNamespace(monotonic=lambda: float(next(uhr))))
    monkeypatch.setattr(bambu_suche, "_oeffnen", lambda port: socks[port])
    monkeypatch.setattr(
        bambu_suche.select,
        "select",
        lambda lesen, _s, _f, _t: ([s for s in lesen if s.daten], [], []),
    )
    return suche(dauer, eindeutig)


def test_suche_ohne_doppelte_und_mit_prueftem_inhalt(monkeypatch: pytest.MonkeyPatch) -> None:
    zweiter = datagramm(USN="01S00C000000001", Location="10.0.0.9", **{"DevModel.bambu.com": "N2S"})
    s2021 = FakeUdp([datagramm(), b"Muell", datagramm(Location="8.8.8.8", USN="01S00C000000002"), zweiter])
    s1990 = FakeUdp([datagramm(), b"X" * 5000])
    ergebnis = lauf_suche(monkeypatch, {2021: s2021, 1990: s1990})
    assert sorted(d["serial"] for d in ergebnis) == ["01P00A381200321", "01S00C000000001"]
    assert {d["serial"]: d["model"] for d in ergebnis}["01S00C000000001"] == "A1"
    assert s2021.zu and s1990.zu


@pytest.mark.parametrize("zweite", ["01P00A381200321", "01p00a381200321"])
def test_suche_eindeutig_wirft_serial_von_zwei_adressen_raus(monkeypatch: pytest.MonkeyPatch, zweite: str) -> None:
    daten = [datagramm(), datagramm(USN=zweite, Location="10.0.0.9"), datagramm(USN="01S00C000000001", Location="10.0.0.8")]
    seriennummern = lambda e: sorted(d["serial"].upper() for d in e)  # noqa: E731
    assert seriennummern(lauf_suche(monkeypatch, {2021: FakeUdp(daten), 1990: None})) == ["01P00A381200321", "01S00C000000001"]
    assert seriennummern(lauf_suche(monkeypatch, {2021: FakeUdp(daten), 1990: None}, eindeutig=True)) == ["01S00C000000001"]


def test_suche_hoechstens_50_drucker(monkeypatch: pytest.MonkeyPatch) -> None:
    viele = [datagramm(USN=f"SN{i:08d}") for i in range(80)]
    ergebnis = lauf_suche(monkeypatch, {2021: FakeUdp(viele), 1990: None}, dauer=500)
    assert len(ergebnis) == 50
    # ein schon bekannter Drucker bleibt auch bei vollem Verzeichnis aktuell
    assert {d["serial"] for d in ergebnis} == {f"SN{i:08d}" for i in range(50)}


def test_suche_ein_port_belegt_der_andere_geht(monkeypatch: pytest.MonkeyPatch) -> None:
    assert [d["serial"] for d in lauf_suche(monkeypatch, {2021: None, 1990: FakeUdp([datagramm()])})] == [SERIAL]


def test_suche_kein_port_frei_ist_leer_ohne_fehler(monkeypatch: pytest.MonkeyPatch) -> None:
    assert lauf_suche(monkeypatch, {2021: None, 1990: None}) == []


class FakeSocket:
    """Nimmt die Einstellungen von _oeffnen entgegen und kann beim Binden scheitern."""

    belegt = False
    letzte: "FakeSocket"

    def __init__(self, *args) -> None:
        self.opts: list[tuple] = []
        self.gebunden = None
        self.zu = False
        FakeSocket.letzte = self

    def setsockopt(self, *args) -> None:
        self.opts.append(args)

    def bind(self, adresse) -> None:
        if FakeSocket.belegt:
            raise OSError("in use")
        self.gebunden = adresse

    def close(self) -> None:
        self.zu = True


def test_oeffnen_tritt_der_gruppe_bei_und_gibt_bei_fehler_auf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bambu_suche, "socket", SimpleNamespace(**{**vars(socket), "socket": FakeSocket}))
    FakeSocket.belegt = False
    sock = bambu_suche._oeffnen(2021)
    assert sock is FakeSocket.letzte and sock.gebunden == ("", 2021)
    namen = {o[1] for o in sock.opts}
    assert socket.SO_REUSEADDR in namen and socket.IP_ADD_MEMBERSHIP in namen
    if hasattr(socket, "SO_REUSEPORT"):
        assert socket.SO_REUSEPORT in namen
    gruppe = next(o[2] for o in sock.opts if o[1] == socket.IP_ADD_MEMBERSHIP)
    assert gruppe[:4] == socket.inet_aton("239.255.255.250")
    FakeSocket.belegt = True
    assert bambu_suche._oeffnen(2021) is None and FakeSocket.letzte.zu
    FakeSocket.belegt = False


# ── TLS ──
def neues_zertifikat(name: str = "drucker") -> tuple[str, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ich = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    jetzt = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(ich)
        .issuer_name(ich)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(jetzt - datetime.timedelta(days=1))
        .not_valid_after(jetzt + datetime.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    schluessel = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return pem, schluessel


@pytest.fixture(scope="module")
def cert_a() -> tuple[str, bytes]:
    return neues_zertifikat("a")


@pytest.fixture(scope="module")
def cert_b() -> tuple[str, bytes]:
    return neues_zertifikat("b")


def handshake(client_ctx: ssl.SSLContext, cert: tuple[str, bytes], tmp_path) -> ssl.SSLObject:
    """Ein Handshake im Speicher (ohne Socket) gegen einen Drucker mit diesem Zertifikat."""
    (tmp_path / "c.pem").write_text(cert[0])
    (tmp_path / "k.pem").write_bytes(cert[1])
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    c_in, c_out, s_in, s_out = (ssl.MemoryBIO() for _ in range(4))
    client = client_ctx.wrap_bio(c_in, c_out)
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    fertig = [False, False]
    for _ in range(20):
        for i, (seite, ein, aus, gegen) in enumerate(((client, c_in, c_out, s_in), (server, s_in, s_out, c_in))):
            if not fertig[i]:
                try:
                    seite.do_handshake()
                    fertig[i] = True
                except ssl.SSLWantReadError:
                    pass
            if aus.pending:
                gegen.write(aus.read())
        if all(fertig):
            return client
    raise AssertionError("Handshake kommt nicht zum Ende")


def test_kontext_ohne_zertifikat_prueft_nichts_laedt_aber_auch_nichts() -> None:
    ctx = tls.kontext(None)
    assert ctx.verify_mode == ssl.CERT_NONE and not ctx.check_hostname
    assert ctx.maximum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.cert_store_stats() == {"x509": 0, "crl": 0, "x509_ca": 0}
    assert tls.kontext([]).verify_mode == ssl.CERT_NONE


def test_kontext_mit_zertifikat_vertraut_nur_diesem(cert_a, cert_b) -> None:
    ctx = tls.kontext([cert_a[0]])
    assert ctx.verify_mode == ssl.CERT_REQUIRED and not ctx.check_hostname
    assert ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
    assert ctx.maximum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.cert_store_stats()["x509"] == 1  # keine Zertifikate des Systems
    assert tls.kontext([cert_a[0], cert_b[0]]).cert_store_stats()["x509"] == 2
    with pytest.raises(ssl.SSLError):
        tls.kontext(["kein zertifikat"])


def test_handshake_mit_gemerktem_zertifikat(cert_a, cert_b, tmp_path) -> None:
    sitzung = handshake(tls.kontext([cert_a[0]]), cert_a, tmp_path)
    assert sitzung.version() == "TLSv1.2"  # der Drucker könnte mehr, wir bleiben bei 1.2
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(tls.kontext([cert_b[0]]), cert_a, tmp_path)  # ein anderes Zertifikat
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(tls.kontext([neues_zertifikat("c")[0]]), cert_a, tmp_path)
    handshake(tls.kontext([cert_b[0], cert_a[0]]), cert_a, tmp_path)


def test_ohne_zertifikat_geht_der_handshake_und_das_zertifikat_ist_lesbar(cert_a, tmp_path) -> None:
    sitzung = handshake(tls.kontext(None), cert_a, tmp_path)
    assert ssl.DER_cert_to_PEM_cert(sitzung.getpeercert(binary_form=True)) == cert_a[0]


class FakeVerbindung:
    def __init__(self, der: bytes | None) -> None:
        self.der = der

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None: ...

    def getpeercert(self, binary_form: bool = False) -> bytes | None:
        return self.der

    def close(self) -> None: ...


def test_zertifikat_gibt_pem_zurueck_und_meldet_fehlende_zertifikate(monkeypatch, cert_a) -> None:
    der = ssl.PEM_cert_to_DER_cert(cert_a[0])
    aufrufe = []
    monkeypatch.setattr(tls, "_verbinden", lambda ip, port, ctx, t: aufrufe.append((ip, port, ctx.verify_mode)) or FakeVerbindung(der))
    assert tls.zertifikat(IP, 8883) == cert_a[0]
    assert aufrufe == [(IP, 8883, ssl.CERT_NONE)]
    monkeypatch.setattr(tls, "_verbinden", lambda *a: FakeVerbindung(None))
    with pytest.raises(OSError):
        tls.zertifikat(IP, 8883)


def test_pruefe_ordnet_die_fehler_zu(monkeypatch, cert_a) -> None:
    def ergebnis(wert):
        def verbinden(*a):
            if isinstance(wert, Exception):
                raise wert
            return FakeVerbindung(b"")

        return verbinden

    for wert, soll in (
        (None, "ok"),
        (ssl.SSLCertVerificationError(), "cert"),
        (ConnectionRefusedError(), "unreachable"),
        (TimeoutError(), "unreachable"),
        (ssl.SSLError(), "unreachable"),
        (ssl.SSLEOFError(), "unreachable"),
    ):
        monkeypatch.setattr(tls, "_verbinden", ergebnis(wert))
        assert tls.pruefe(IP, 8883, [cert_a[0]]) == soll


def test_zertifikat_und_pruefe_nur_im_heimnetz(cert_a) -> None:
    with patch.object(tls.socket, "create_connection") as verbinden:
        with pytest.raises(OSError):
            tls.zertifikat("8.8.8.8", 8883)
        assert tls.pruefe("8.8.8.8", 8883, [cert_a[0]]) == "unreachable"
    verbinden.assert_not_called()


@pytest.mark.parametrize("host", ["192.168.1.5", " 10.0.0.2 "])
def test_aufloesen_gibt_heimnetz_adressen_zurueck(host: str) -> None:
    assert tls.aufloesen(host) == host.strip()


def test_aufloesen_loest_namen_auf_und_lehnt_andere_ab(monkeypatch: pytest.MonkeyPatch) -> None:
    def antwort(*adressen: str):
        return lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ad, 0)) for ad in adressen]

    monkeypatch.setattr(tls.socket, "getaddrinfo", antwort("8.8.8.8", "192.168.1.9"))
    assert tls.aufloesen("p1s-werkstatt.fritz.box") == "192.168.1.9"
    monkeypatch.setattr(tls.socket, "getaddrinfo", antwort("8.8.8.8"))
    with pytest.raises(OSError) as err:
        tls.aufloesen("geheimer-name.example.org")
    assert "geheimer-name" not in str(err.value)
    monkeypatch.setattr(tls.socket, "getaddrinfo", antwort("127.0.0.1"))
    with pytest.raises(OSError):
        tls.aufloesen("localhost")
    for kaputt in ("", "   ", "a" * 300, "8.8.8.8", "169.254.3.3"):
        with pytest.raises(OSError):
            tls.aufloesen(kaputt)
    monkeypatch.setattr(tls.socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(socket.gaierror(-2, "x")))
    with pytest.raises(OSError):
        tls.aufloesen("gibt-es-nicht.invalid")
    monkeypatch.setattr(tls.socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(UnicodeError("x")))
    with pytest.raises(OSError):
        tls.aufloesen("a..b")


# ── FTPS mit Zertifikat ──
class FakeFtp:
    def __init__(self, context, timeout) -> None:
        self.context = context

    def connect(self, ip, port) -> None: ...
    def login(self, user, code) -> None: ...
    def prot_p(self) -> None: ...
    def voidcmd(self, cmd) -> None: ...
    def close(self) -> None: ...


def test_connect_printer_mit_zertifikat_nutzt_den_pruefenden_kontext(cert_a) -> None:
    with patch.object(ftps, "BambuFtps", FakeFtp):
        mit = ftps.connect_printer(IP, CODE, [cert_a[0]])
        ohne = ftps.connect_printer(IP, CODE)
    assert mit.context.verify_mode == ssl.CERT_REQUIRED and mit.context.cert_store_stats()["x509"] == 1
    assert ohne.context.verify_mode == ssl.CERT_NONE
    assert mit.context.maximum_version == ohne.context.maximum_version == ssl.TLSVersion.TLSv1_2


def test_connect_printer_mit_falschem_zertifikat_bricht_vor_dem_code_ab(cert_a, cert_b) -> None:
    class Stumm(FakeFtp):
        def connect(self, ip, port) -> None:
            raise ssl.SSLCertVerificationError

        def login(self, user, code) -> None:
            raise AssertionError("der Code darf nie gesendet werden")

    with patch.object(ftps, "BambuFtps", Stumm), pytest.raises(ssl.SSLCertVerificationError):
        ftps.connect_printer(IP, CODE, [cert_b[0]])


# ── MQTT mit Attrappe ──
OK = ReasonCode(PacketTypes.CONNACK, "Success")


def abgelehnt(name: str) -> ReasonCode:
    return ReasonCode(PacketTypes.CONNACK, name)


class Nachricht:
    def __init__(self, payload: bytes | str | dict) -> None:
        if isinstance(payload, dict):
            payload = json.dumps(payload)
        self.payload = payload.encode() if isinstance(payload, str) else payload


class FakeClient:
    """Ersetzt paho: merkt sich die Aufrufe, die Ereignisse löst der Test selbst aus."""

    instanzen: list["FakeClient"] = []
    ablauf = None  # Funktion(client), läuft in loop_start in einem Thread

    def __init__(self, api, *args, **kwargs) -> None:
        self.api = api
        self.aufrufe: list[tuple] = []
        self.on_connect = self.on_connect_fail = self.on_disconnect = self.on_message = None
        self.thread: threading.Thread | None = None
        FakeClient.instanzen.append(self)

    def tls_set_context(self, ctx) -> None:
        self.ctx = ctx

    def username_pw_set(self, user, passwort) -> None:
        self.login = (user, passwort)

    def reconnect_delay_set(self, kleinste, groesste) -> None:
        self.verzoegerung = (kleinste, groesste)

    def connect_async(self, host, port, keepalive) -> None:
        self.ziel = (host, port, keepalive)

    def loop_start(self) -> None:
        self.aufrufe.append(("loop_start",))
        if FakeClient.ablauf:
            self.thread = threading.Thread(target=FakeClient.ablauf, args=(self,), daemon=True)
            self.thread.start()

    def loop_stop(self) -> None:
        self.aufrufe.append(("loop_stop",))
        if self.thread:
            self.thread.join(5)

    def subscribe(self, thema, qos=0) -> None:
        self.aufrufe.append(("subscribe", thema))

    def publish(self, thema, payload, qos=0) -> None:
        self.aufrufe.append(("publish", thema, json.loads(payload)))

    def disconnect(self) -> None:
        self.aufrufe.append(("disconnect",))

    def gesendet(self) -> list[tuple]:
        return [a[1:] for a in self.aufrufe if a[0] == "publish"]


@pytest.fixture(autouse=True)
def attrappe(monkeypatch: pytest.MonkeyPatch):
    FakeClient.instanzen = []
    FakeClient.ablauf = None
    monkeypatch.setattr(
        bambu_mqtt, "mqtt", SimpleNamespace(Client=FakeClient, CallbackAPIVersion=paho_client.CallbackAPIVersion)
    )
    yield


class Ereignisse:
    def __init__(self) -> None:
        self.prints: list[dict] = []
        self.infos: list[dict] = []
        self.status: list[str] = []

    def leser(self, certs=None, **ueber) -> Leser:
        return Leser(
            ueber.get("ip", IP),
            ueber.get("serial", SERIAL),
            CODE,
            certs,
            ueber.get("on_print", self.prints.append),
            ueber.get("on_info", self.infos.append),
            ueber.get("on_status", self.status.append),
        )


def verbunden(cert_a) -> tuple[Ereignisse, Leser, FakeClient]:
    ev = Ereignisse()
    leser = ev.leser([cert_a[0]])
    leser.start()
    client = FakeClient.instanzen[-1]
    client.on_connect(client, None, {}, OK, None)
    return ev, leser, client


def test_leser_baut_den_client_wie_vorgegeben(cert_a) -> None:
    ev = Ereignisse()
    leser = ev.leser([cert_a[0]])
    client = FakeClient.instanzen[-1]
    assert client.api == paho_client.CallbackAPIVersion.VERSION2
    assert client.login == ("bblp", CODE) and client.verzoegerung == (1, 120)
    assert client.ctx.verify_mode == ssl.CERT_REQUIRED and client.ctx.cert_store_stats()["x509"] == 1
    assert client.aufrufe == []  # der Konstruktor verbindet nicht
    leser.start()
    assert client.ziel == (IP, 8883, 60) and client.aufrufe == [("loop_start",)]


def test_leser_abonniert_und_sendet_nur_die_zwei_erlaubten_anfragen(cert_a) -> None:
    ev, leser, client = verbunden(cert_a)
    assert ("subscribe", f"device/{SERIAL}/report") in client.aufrufe
    assert client.gesendet() == [
        (f"device/{SERIAL}/request", {"pushing": {"sequence_id": "0", "command": "pushall"}}),
        (f"device/{SERIAL}/request", {"info": {"sequence_id": "0", "command": "get_version"}}),
    ]
    assert ev.status == ["connected"]
    for beliebig in ({"print": {"command": "stop"}}, {"pushing": {"sequence_id": "0", "command": "start"}}, {}):
        with pytest.raises(ValueError):
            leser._senden(beliebig)
    assert len(client.gesendet()) == 2


def test_pushall_hoechstens_alle_300_s_ausser_sofort(monkeypatch: pytest.MonkeyPatch, cert_a) -> None:
    uhr = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(bambu_mqtt, "time", SimpleNamespace(monotonic=lambda: uhr.t))
    ev = Ereignisse()
    leser = ev.leser([cert_a[0]])
    client = FakeClient.instanzen[-1]
    leser.pushall(sofort=True)  # nicht verbunden: nichts geht raus
    assert client.gesendet() == []
    client.on_connect(client, None, {}, OK, None)
    anzahl = lambda: sum(1 for g in client.gesendet() if "pushing" in g[1])  # noqa: E731
    assert anzahl() == 1
    uhr.t += 299
    leser.pushall()
    assert anzahl() == 1
    uhr.t += 1
    leser.pushall()
    assert anzahl() == 2
    leser.pushall()
    assert anzahl() == 2
    leser.pushall(sofort=True)
    assert anzahl() == 3
    client.on_connect(client, None, {}, OK, None)  # nach dem Wiederverbinden gleich wieder
    assert anzahl() == 4


@pytest.mark.parametrize("name", ["Bad user name or password", "Not authorized"])
def test_falscher_code_beendet_das_wiederverbinden(cert_a, name: str) -> None:
    ev = Ereignisse()
    ev.leser([cert_a[0]]).start()
    client = FakeClient.instanzen[-1]
    client.on_connect(client, None, {}, abgelehnt(name), None)
    client.on_disconnect(client, None, None, abgelehnt("Unspecified error"), None)  # der Drucker macht zu
    assert ev.status == ["auth"]
    assert ("disconnect",) in client.aufrufe and ("loop_stop",) not in client.aufrufe
    assert client.gesendet() == []
    client.on_connect_fail(client, None)  # auch ein späterer Fehlschlag fragt nicht mehr nach
    assert ev.status == ["auth"]


def test_anderer_verbindungsfehler_versucht_es_weiter(cert_a) -> None:
    ev = Ereignisse()
    ev.leser([cert_a[0]]).start()
    client = FakeClient.instanzen[-1]
    client.on_connect(client, None, {}, abgelehnt("Server unavailable"), None)
    assert ev.status == ["unreachable"] and ("disconnect",) not in client.aufrufe


def test_anderes_zertifikat_beendet_das_wiederverbinden(cert_a) -> None:
    ev = Ereignisse()
    ev.leser([cert_a[0]]).start()
    client = FakeClient.instanzen[-1]
    with patch.object(tls, "pruefe", return_value="cert") as pruefe:
        client.on_connect_fail(client, None)
        client.on_connect_fail(client, None)
    pruefe.assert_called_once_with(IP, 8883, [cert_a[0]])
    assert ev.status == ["cert"] and ("disconnect",) in client.aufrufe


def test_nicht_erreichbar_bleibt_beim_wiederverbinden(cert_a) -> None:
    ev = Ereignisse()
    ev.leser([cert_a[0]]).start()
    client = FakeClient.instanzen[-1]
    with patch.object(tls, "pruefe", return_value="unreachable"):
        client.on_connect_fail(client, None)
        client.on_connect_fail(client, None)
    assert ev.status == ["unreachable"] and ("disconnect",) not in client.aufrufe
    client.on_connect(client, None, {}, OK, None)
    client.on_disconnect(client, None, None, abgelehnt("Unspecified error"), None)
    assert ev.status == ["unreachable", "connected", "unreachable"]


def test_stop_ist_still_und_mehrfach_aufrufbar(cert_a) -> None:
    ev, leser, client = verbunden(cert_a)
    leser.stop()
    leser.stop()
    client.on_disconnect(client, None, None, ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"), None)
    with patch.object(tls, "pruefe") as pruefe:
        client.on_connect_fail(client, None)
    pruefe.assert_not_called()
    assert ev.status == ["connected"]
    assert client.aufrufe.count(("disconnect",)) == 2 and client.aufrufe.count(("loop_stop",)) == 2
    leser.pushall(sofort=True)
    assert len(client.gesendet()) == 2


def test_nachrichten_werden_geprueft_und_begrenzt(cert_a) -> None:
    ev, leser, client = verbunden(cert_a)
    gross = json.dumps({"print": {"gcode_state": "RUNNING", "x": "a" * (1024 * 1024)}})
    for muell in (
        gross, b"kein json", b"\xff\xfe\xfd", b"", b"[1,2]", b'"x"', b"null", b"42", b'{"foo": 1}',
        b'{"print": [1]}', b'{"print": "x"}', b'{"info": null}', b"[" * 200_000,
    ):  # fmt: skip
        client.on_message(client, None, Nachricht(muell))
    assert ev.prints == [] and ev.infos == []
    grenze = b'{"print": {"gcode_state": "IDLE", "x": "' + b"a" * (1024 * 1024 - 60) + b'"}}'
    assert len(grenze) <= 1024 * 1024
    client.on_message(client, None, Nachricht(grenze))
    client.on_message(client, None, Nachricht({"print": {"gcode_state": "RUNNING"}}))
    client.on_message(client, None, Nachricht({"info": INFO}))
    client.on_message(client, None, Nachricht({"print": {"mc_percent": 1}, "info": INFO, "fremd": 1}))
    assert [p.get("gcode_state") for p in ev.prints] == ["IDLE", "RUNNING", None]
    assert ev.infos == [INFO, INFO]


def test_fehler_im_empfaenger_beendet_den_thread_nicht_und_steht_nicht_im_log(
    cert_a, caplog: pytest.LogCaptureFixture
) -> None:
    def kaputt(_):
        raise RuntimeError(f"{CODE} {IP} {SERIAL}")

    ev = Ereignisse()
    leser = ev.leser([cert_a[0]], on_print=kaputt, on_info=kaputt, on_status=kaputt)
    leser.start()
    client = FakeClient.instanzen[-1]
    with caplog.at_level(logging.DEBUG):
        client.on_connect(client, None, {}, OK, None)
        client.on_message(client, None, Nachricht({"print": {"gcode_state": "IDLE"}, "info": INFO}))
    assert "RuntimeError" in caplog.text
    for geheim in (CODE, IP, SERIAL):
        assert geheim not in caplog.text


def test_leser_nimmt_nur_heimnetz_und_saubere_seriennummern(cert_a) -> None:
    ev = Ereignisse()
    with pytest.raises(OSError):
        ev.leser([cert_a[0]], ip="8.8.8.8")
    for serial in ("+", "#", "a/b", "../../x", "", "1" * 40, "01P00A38120032+"):
        with pytest.raises(ValueError) as err:
            ev.leser([cert_a[0]], serial=serial)
        assert serial not in str(err.value) or serial == ""
    assert FakeClient.instanzen == []  # es entstand nie ein Client


def test_kein_log_enthaelt_code_adresse_oder_seriennummer(cert_a, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        ev, leser, client = verbunden(cert_a)
        with patch.object(tls, "pruefe", return_value="unreachable"):
            client.on_connect_fail(client, None)
        client.on_connect(client, None, {}, abgelehnt("Bad user name or password"), None)
        leser.stop()
        FakeClient.ablauf = lambda c: c.on_connect_fail(c, None)
        with patch.object(tls, "zertifikat", side_effect=OSError(f"{IP} {CODE}")), pytest.raises(NichtErreichbar):
            einmal_lesen(IP, SERIAL, CODE)
    assert caplog.records
    for geheim in (CODE, IP, SERIAL):
        assert geheim not in caplog.text
        assert all(geheim not in str(r.args) for r in caplog.records)


# ── einmal_lesen ──
def spiele(*schritte) -> None:
    """Was der Attrappen-Client nach loop_start tut: Ereignisse in dieser Reihenfolge."""

    def ablauf(client: FakeClient) -> None:
        for schritt in schritte:
            schritt(client)

    FakeClient.ablauf = ablauf


def verbinden(c: FakeClient) -> None:
    c.on_connect(c, None, {}, OK, None)


def sende(payload: dict):
    return lambda c: c.on_message(c, None, Nachricht(payload))


def test_einmal_lesen_liefert_den_gemischten_stand_samt_info(cert_a) -> None:
    spiele(
        verbinden,
        sende({"print": {"mc_percent": 3}}),  # P1 und A1: erst ein Delta ohne gcode_state
        sende({"print": {"gcode_state": "IDLE", "ams": {"ams": []}}}),
        lambda c: time.sleep(0.05),
        sende({"info": INFO}),
    )
    erg = einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=5)
    assert erg == {
        "print": {"mc_percent": 3, "gcode_state": "IDLE", "ams": {"ams": []}},
        "info": INFO,
        "certs": [cert_a[0]],
    }
    client = FakeClient.instanzen[-1]
    assert [g[1] for g in client.gesendet()] == [
        {"pushing": {"sequence_id": "0", "command": "pushall"}},
        {"info": {"sequence_id": "0", "command": "get_version"}},
    ]
    assert ("loop_stop",) in client.aufrufe  # der Client läuft danach nicht weiter


def test_einmal_lesen_ohne_info_wartet_nicht_ewig(cert_a) -> None:
    spiele(verbinden, sende({"print": {"gcode_state": "RUNNING"}}))
    t0 = time.monotonic()
    erg = einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=5)
    assert erg["info"] is None and erg["print"] == {"gcode_state": "RUNNING"}
    assert time.monotonic() - t0 < 4


def test_einmal_lesen_merkt_sich_zuerst_das_zertifikat(cert_a) -> None:
    spiele(verbinden, sende({"print": {"gcode_state": "IDLE"}}))
    with patch.object(tls, "zertifikat", return_value=cert_a[0]) as holen:
        erg = einmal_lesen(IP, SERIAL, CODE, None, timeout=5)
    holen.assert_called_once()
    assert erg["certs"] == [cert_a[0]]
    # der Client bekam den prüfenden Kontext, nie eine ungeprüfte Verbindung
    assert FakeClient.instanzen[-1].ctx.verify_mode == ssl.CERT_REQUIRED


def test_einmal_lesen_drucker_aus_ist_nicht_erreichbar_und_der_code_geht_nirgends_hin() -> None:
    with patch.object(tls, "zertifikat", side_effect=ConnectionRefusedError(f"{IP}")):
        with pytest.raises(NichtErreichbar) as err:
            einmal_lesen(IP, SERIAL, CODE)
    assert str(err.value) == "" and err.value.__cause__ is None and err.value.__suppress_context__
    assert FakeClient.instanzen == []
    with pytest.raises(NichtErreichbar):
        einmal_lesen("8.8.8.8", SERIAL, CODE, ["x"])
    assert FakeClient.instanzen == []


def test_einmal_lesen_falscher_code(cert_a) -> None:
    spiele(lambda c: c.on_connect(c, None, {}, abgelehnt("Bad user name or password"), None))
    t0 = time.monotonic()
    with pytest.raises(CodeFalsch):
        einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=5)
    assert time.monotonic() - t0 < 2  # kein Warten bis zur Zeitüberschreitung


def test_einmal_lesen_anderes_zertifikat(cert_a) -> None:
    spiele(lambda c: c.on_connect_fail(c, None))
    with patch.object(tls, "pruefe", return_value="cert"), pytest.raises(ZertifikatAnders):
        einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=5)


def test_einmal_lesen_zeitueberschreitung(cert_a) -> None:
    spiele(lambda c: c.on_connect_fail(c, None))
    with patch.object(tls, "pruefe", return_value="unreachable"), pytest.raises(NichtErreichbar):
        einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=0.3)
    spiele(verbinden)  # verbunden, aber der Drucker schickt nichts
    with pytest.raises(KeineDaten):
        einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=0.3)
    spiele(verbinden, sende({"print": {"mc_percent": 5}}))  # nie ein gcode_state
    with pytest.raises(KeineDaten):
        einmal_lesen(IP, SERIAL, CODE, [cert_a[0]], timeout=0.3)
