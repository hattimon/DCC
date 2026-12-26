"""The Docker SDK over SSH, against a real SSH server instead of a mocked client."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest

import paramiko

APP_ROOT = Path(__file__).resolve().parents[1]
for path in (APP_ROOT.parents[1], APP_ROOT):
    sys.path.insert(0, str(path))

from remote_api import ssh_docker_client

MAX_SESSIONS = 10  # The default of sshd.


class Host(paramiko.ServerInterface):
    def __init__(self, owner):
        self.owner = owner

    def get_allowed_auths(self, _username):
        return "password"

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("operator", "only-for-this-test") else paramiko.AUTH_FAILED

    def check_channel_request(self, _kind, _number):
        with self.owner.lock:
            if self.owner.sessions >= MAX_SESSIONS:
                return paramiko.OPEN_FAILED_CONNECT_FAILED
            self.owner.sessions += 1
            self.owner.most = max(self.owner.most, self.owner.sessions)
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.owner.commands.add(command.decode())
        threading.Thread(target=self.owner.docker, args=(channel,), daemon=True).start()
        return True


class DockerOverSshTests(unittest.TestCase):
    def setUp(self):
        self.lock, self.sessions, self.most, self.commands, self.paths = threading.Lock(), 0, 0, set(), []
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.key = paramiko.ECDSAKey.generate()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        port = self.listener.getsockname()[1]
        self.known = Path(folder.name) / "known_hosts"
        self.known.write_text(f"[127.0.0.1]:{port} {self.key.get_name()} {self.key.get_base64()}\n", encoding="utf-8")
        self.transports = []
        self.addCleanup(lambda: [item.close() for item in self.transports])
        threading.Thread(target=self.accept, daemon=True).start()
        self.profile = {"id": "far", "kind": "ssh", "host": "127.0.0.1", "port": port, "username": "operator", "ssh_auth": "password",
                        "known_hosts_path": str(self.known), "credentials": {"password": "only-for-this-test"}}

    def accept(self):
        while True:
            try:
                connection, _address = self.listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(connection)
            transport.add_server_key(self.key)
            self.transports.append(transport)
            try:
                transport.start_server(server=Host(self))
            except (paramiko.SSHException, EOFError):
                pass

    def docker(self, channel):
        """What `docker system dial-stdio` offers: one keep-alive HTTP connection."""
        data = b""
        try:
            while True:
                while b"\r\n\r\n" not in data:
                    part = channel.recv(4096)
                    if not part:
                        return
                    data += part
                head, data = data.split(b"\r\n\r\n", 1)
                path = head.split(b" ", 2)[1].decode()
                self.paths.append(path)
                body = json.dumps({"ApiVersion": "1.41"} if path == "/version" else {"Id": path.split("/")[3]}).encode()
                channel.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        except (OSError, EOFError):
            pass  # The client has disconnected.
        finally:
            channel.close()
            with self.lock:
                self.sessions -= 1

    def test_many_requests_fit_in_the_session_limit_of_sshd(self):
        client = ssh_docker_client(self.profile)
        self.addCleanup(client.close)
        self.assertEqual(client.api._version, "1.41", "An older engine keeps its own API version")
        names = [f"container{number}" for number in range(MAX_SESSIONS * 3)]
        self.assertEqual([client.api.inspect_container(name)["Id"] for name in names], names)
        self.assertEqual(self.commands, {"docker system dial-stdio"})
        self.assertLessEqual(self.most, 4)

    def test_parallel_requests_fit_in_the_session_limit_of_sshd(self):
        client = ssh_docker_client(self.profile)
        self.addCleanup(client.close)
        results, errors = [], []

        def work(number):
            try:
                results.append(client.api.inspect_container(f"container{number}")["Id"])
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=work, args=(number,)) for number in range(6)]
        [thread.start() for thread in threads]
        [thread.join(20) for thread in threads]
        self.assertEqual((len(results), errors), (6, []))

    def test_an_unknown_host_key_is_refused(self):
        other = paramiko.ECDSAKey.generate()
        self.known.write_text(f"[127.0.0.1]:{self.profile['port']} {other.get_name()} {other.get_base64()}\n", encoding="utf-8")
        with self.assertRaises(paramiko.SSHException):
            ssh_docker_client(self.profile)
        self.assertEqual(self.paths, [])


if __name__ == "__main__":
    unittest.main()
