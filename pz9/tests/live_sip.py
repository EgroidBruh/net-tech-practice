"""Minimal RFC 3261 / RFC 4733 operator for the disposable integration stack."""

import hashlib, re, socket, struct, threading, time
from uuid import uuid4


class Operator:
    def __init__(
        self,
        extension,
        mode="confirm",
        host="freeswitch",
        password="local-sip-password",
    ):
        self.extension = extension
        self.mode = mode
        self.password = password
        self.sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sip.bind(("0.0.0.0", 0))
        self.sip.connect((host, 5060))
        self.sip.settimeout(1)
        self.ip, self.port = self.sip.getsockname()
        self.rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp.bind(("0.0.0.0", 0))
        self.stop = threading.Event()
        self.invites = set()
        self.audio_packets = 0

    def parse(self, data):
        lines = data.decode().split("\r\n")
        headers = {}
        for line in lines[1:]:
            if not line:
                break
            k, v = line.split(":", 1)
            headers.setdefault(k.lower(), []).append(v.strip())
        return lines[0], headers

    def register(self):
        call_id = str(uuid4())

        def send(sequence, auth=""):
            self.sip.send(
                (
                    f"REGISTER sip:localhost SIP/2.0\r\nVia: SIP/2.0/UDP {self.ip}:{self.port};branch=z9hG4bK{uuid4().hex};rport\r\nFrom: <sip:{self.extension}@localhost>;tag=test\r\nTo: <sip:{self.extension}@localhost>\r\nCall-ID: {call_id}\r\nCSeq: {sequence} REGISTER\r\nContact: <sip:{self.extension}@{self.ip}:{self.port};transport=udp>\r\nExpires: 180\r\nMax-Forwards: 70\r\n{auth}Content-Length: 0\r\n\r\n"
                ).encode()
            )

        send(1)
        line, headers = self.parse(self.sip.recv(65536))
        assert "401" in line, line
        pairs = re.findall(
            r'(\w+)=(?:"([^"]*)"|([^,\s]+))', headers["www-authenticate"][0]
        )
        challenge = {k: q or p for k, q, p in pairs}
        realm = challenge["realm"]
        nonce = challenge["nonce"]
        cnonce = uuid4().hex
        md5 = lambda value: hashlib.md5(value.encode()).hexdigest()
        digest = md5(
            f"{md5(f'{self.extension}:{realm}:{self.password}')}:{nonce}:00000001:{cnonce}:auth:{md5('REGISTER:sip:localhost')}"
        )
        send(
            2,
            f'Authorization: Digest username="{self.extension}", realm="{realm}", nonce="{nonce}", uri="sip:localhost", response="{digest}", algorithm=MD5, qop=auth, nc=00000001, cnonce="{cnonce}"\r\n',
        )
        line, _ = self.parse(self.sip.recv(65536))
        assert "200" in line, line
        threading.Thread(target=self.run, daemon=True).start()

    def respond(self, headers, status, reason, body=""):
        lines = [f"SIP/2.0 {status} {reason}"]
        for k in ("via", "from", "to", "call-id", "cseq"):
            for value in headers[k]:
                if k == "to" and "tag=" not in value:
                    value += ";tag=answer"
                lines.append(f"{k}: {value}")
        lines.append(
            f"Contact: <sip:{self.extension}@{self.ip}:{self.port};transport=udp>"
        )
        if body:
            lines.append("Content-Type: application/sdp")
        lines.append(f"Content-Length: {len(body)}")
        self.sip.send(("\r\n".join(lines) + "\r\n\r\n" + body).encode())

    def media(self, target, done):
        seq = 0
        self.rtp.settimeout(0.001)
        while not done.wait(0.02) and not self.stop.is_set():
            if self.mode == "confirm" and 35 <= seq < 45:
                payload = struct.pack(
                    "!BBH", 11, 138 if seq >= 40 else 10, min(seq - 34, 6) * 160
                )
                packet = (
                    struct.pack("!BBHII", 128, 101, seq % 65536, 35 * 160, 42) + payload
                )
            else:
                packet = (
                    struct.pack("!BBHII", 128, 0, seq % 65536, seq * 160, 42)
                    + b"\xff" * 160
                )
            self.rtp.sendto(packet, target)
            seq += 1
            try:
                data, _ = self.rtp.recvfrom(4096)
                if len(data) > 12:
                    self.audio_packets += 1
            except socket.timeout:
                pass

    def run(self):
        current = None
        while not self.stop.is_set():
            try:
                data = self.sip.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            line, h = self.parse(data)
            method = line.split()[0]
            if method == "INVITE":
                self.invites.add(h["call-id"][0])
                if self.mode == "busy":
                    self.respond(h, 486, "Busy Here")
                    continue
                self.respond(h, 180, "Ringing")
                if self.mode == "no-answer":
                    continue
                offer = data.decode().split("\r\n\r\n", 1)[1]
                port = int(re.search(r"m=audio (\d+)", offer).group(1))
                if current:
                    current.set()
                current = threading.Event()
                threading.Thread(
                    target=self.media,
                    args=((self.sip.getpeername()[0], port), current),
                    daemon=True,
                ).start()
                body = f"v=0\r\no=test 1 1 IN IP4 {self.ip}\r\ns=test\r\nc=IN IP4 {self.ip}\r\nt=0 0\r\nm=audio {self.rtp.getsockname()[1]} RTP/AVP 0 101\r\na=rtpmap:0 PCMU/8000\r\na=rtpmap:101 telephone-event/8000\r\na=fmtp:101 0-16\r\na=sendrecv\r\n"
                self.respond(h, 200, "OK", body)
            elif method in ("BYE", "CANCEL", "OPTIONS"):
                self.respond(h, 200, "OK")
                if method in ("BYE", "CANCEL") and current:
                    current.set()

    def close(self):
        self.stop.set()
        time.sleep(0.05)
        self.sip.close()
        self.rtp.close()
