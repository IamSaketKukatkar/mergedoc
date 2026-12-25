import socket
import struct
import threading

import pytest

from mergedoc import Doc
from mergedoc.net import (
    MAX_FRAME,
    MSG_SV,
    MSG_UPDATE,
    EditorClient,
    ProtocolError,
    RelayThread,
    check_loopback,
    frame,
)

pytestmark = pytest.mark.tcp


@pytest.fixture
def relay():
    thread = RelayThread()
    thread.start()
    clients = []

    def connect(doc=None, online=True):
        client = EditorClient(thread.relay.port, doc=doc)
        clients.append(client)
        if online:
            client.connect()
        return client

    thread.connect = connect
    yield thread
    for client in clients:
        client.disconnect()
    thread.stop()


def text(client):
    return client.doc.get_text("text").to_string()


def same(*clients):
    return lambda: len({c.doc.save() for c in clients}) == 1


def test_live_edits_reach_the_other_editor(relay):
    a, b = relay.connect(), relay.connect()
    with a.lock:
        a.doc.get_text("text").insert(0, "Hello 😀")
    assert b.wait_until(lambda: text(b) == "Hello 😀")
    with b.lock:
        b.doc.get_text("text").append("!")
    assert a.wait_until(lambda: text(a) == "Hello 😀!")


def test_offline_edits_merge_after_reconnect(relay):
    a, b = relay.connect(), relay.connect()
    with a.lock:
        a.doc.get_text("text").insert(0, "base")
    assert b.wait_until(lambda: text(b) == "base")
    b.disconnect()
    assert not b.online
    with b.lock:
        b.doc.get_text("text").append(" + offline")
        b.doc.get_counter("n").increment(2)
    with a.lock:
        a.doc.get_text("text").insert(0, "online + ")
    b.connect()
    assert a.wait_until(lambda: "offline" in text(a) and same(a, b)())
    assert text(a) == text(b) == "online + base + offline"
    assert a.doc.get_counter("n").value == 2


def test_late_joiner_gets_everything_from_the_relay(relay):
    a = relay.connect()
    with a.lock:
        a.doc.get_text("text").insert(0, "written before anyone else arrived")
        a.doc.get_map("m").set("k", 1)
    assert a.wait_until(lambda: relay.relay.doc.to_json() == a.doc.to_json())
    a.disconnect()  # the author leaves; only the relay still has the content
    late = relay.connect()
    assert late.wait_until(lambda: late.doc.to_json() == a.doc.to_json())


def test_editing_before_ever_connecting(relay):
    doc = Doc(5)
    doc.get_text("text").insert(0, "typed on a plane")
    a = relay.connect(doc=doc, online=False)
    b = relay.connect()
    a.connect()
    a.connect()  # connecting twice is harmless
    assert b.wait_until(lambda: text(b) == "typed on a plane")


def test_relay_survives_clients_that_send_garbage(relay):
    good = relay.connect()
    port = relay.relay.port
    for junk in (
        b"\x00\x00\x00\x05\x02abcd",  # an UPDATE that is not an update
        struct.pack(">IB", MAX_FRAME + 1, MSG_UPDATE),  # absurd length
        struct.pack(">IB", 0, MSG_SV),  # zero length
        b"\x00\x00\x00\x02\x63x",  # unknown message type
        b"\x00\x00",  # hangs up mid-header
    ):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(junk)
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(5)
            try:
                while sock.recv(4096):  # the relay closes the connection on us
                    pass
            except OSError:
                pass  # a reset instead of a clean close is just as good (Windows)
    with good.lock:
        good.doc.get_text("text").insert(0, "still fine")
    other = relay.connect()
    assert other.wait_until(lambda: text(other) == "still fine")


def test_relay_reloads_its_file_after_a_restart(tmp_path):
    path = str(tmp_path / "relay.mdoc")
    first = RelayThread(path=path)
    port = first.start()
    a = EditorClient(port)
    a.connect()
    with a.lock:
        a.doc.get_text("text").insert(0, "saved by the relay")
    assert a.wait_until(lambda: first.relay.doc.to_json() == a.doc.to_json())
    a.disconnect()
    first.stop()
    assert Doc.load_file(path).to_json() == {"text": "saved by the relay"}

    second = RelayThread(path=path)
    port = second.start()
    b = EditorClient(port)
    b.connect()
    try:
        assert b.wait_until(lambda: text(b) == "saved by the relay")
    finally:
        b.disconnect()
        second.stop()


def test_many_concurrent_writers_converge(relay):
    clients = [relay.connect() for _ in range(4)]

    def work(client, tag):
        for i in range(40):
            with client.lock:
                t = client.doc.get_text("text")
                t.insert(len(t) // 2, f"{tag}{i} ")
                client.doc.get_counter("n").increment()

    threads = [threading.Thread(target=work, args=(c, "abcd"[i])) for i, c in enumerate(clients)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert clients[0].wait_until(
        lambda: same(*clients)() and clients[0].doc.get_counter("n").value == 160, timeout=20
    )
    for client in clients:
        client.doc.check()


def test_connect_to_a_closed_port_raises_oserror():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = EditorClient(port)
    with pytest.raises(OSError):
        client.connect(timeout=2)
    assert not client.online
    with client.lock:
        client.doc.get_text("text").insert(0, "offline edits still work")


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "example.com", "::"])
def test_only_loopback_addresses_are_allowed(host):
    with pytest.raises(ValueError):
        check_loopback(host)


def test_loopback_addresses_pass():
    assert check_loopback("127.0.0.1") == "127.0.0.1"
    assert check_loopback("localhost") == "127.0.0.1"
    assert check_loopback("::1") == "::1"


def test_frame_limit():
    assert frame(MSG_SV, b"ab") == b"\x00\x00\x00\x03\x01ab"
    with pytest.raises(ProtocolError):
        frame(MSG_UPDATE, bytes(MAX_FRAME))
