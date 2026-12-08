import argparse
import base64
import configparser
import fcntl
import io
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_DIR / 'data'
SERVER_CONFIG = DATA_DIR / 'server.conf'
CLIENTS_DIR = DATA_DIR / 'clients'
SERVICE = 'amneziawg'
COMPOSE_BACKEND = 'compose'
INTERFACE = 'awg0'
VPN_ADDRESS = ipaddress.IPv4Interface('10.66.66.1/24')
INTERNAL_PORT = 51820
SERVER_ONLY_FIELDS = {'privatekey', 'listenport', 'fwmark'}
CLIENT_INTERFACE_FIELDS = ('PrivateKey', 'Address', 'DNS', 'MTU')
KEY_PATTERN = re.compile(r'[A-Za-z0-9+/]{43}=')
PEER_SECTION = re.compile(r'^\s*\[Peer]\s*$', re.IGNORECASE | re.MULTILINE)
ALLOWED_IPS = re.compile(r'^[ \t]*AllowedIPs[ \t]*=[ \t]*([^#\r\n]+)', re.IGNORECASE | re.MULTILINE)


class GeneratorError(Exception):
    pass


def _run(*command: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        command,
        cwd=PROJECT_DIR,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = KEY_PATTERN.sub('<key hidden>', result.stderr.strip())
        raise GeneratorError(f'{" ".join(command)} returned {result.returncode}. {detail}'.rstrip())
    return result.stdout.strip()


def _awg(backend: str, *arguments: str, input_text: str | None = None, bootstrap: bool = False) -> str:
    if backend != COMPOSE_BACKEND:
        return _run(backend, *arguments, input_text=input_text)
    if bootstrap:
        return _run('docker', 'compose', 'run', '--rm', '-T', '--entrypoint', 'awg', SERVICE, *arguments)
    return _run('docker', 'compose', 'exec', '-T', SERVICE, 'awg', *arguments, input_text=input_text)


def _key(value: str) -> str:
    if not KEY_PATTERN.fullmatch(value):
        raise GeneratorError('Expected a 32-byte AmneziaWG key in base64.')
    return value


def _write_private(path: Path, contents: str) -> None:
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as staged:
        temporary_path = Path(staged.name)
        try:
            staged.write(contents)
            staged.flush()
            os.fsync(staged.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def _read_config(contents: str) -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#',))
    config.optionxform = str
    config.read_string(contents)
    return config


def _server_interface(contents: str) -> configparser.SectionProxy:
    return _read_config(PEER_SECTION.split(contents, maxsplit=1)[0])['Interface']


def _init_server(backend: str) -> Path:
    if SERVER_CONFIG.exists():
        return SERVER_CONFIG

    private_key = _key(_awg(backend, 'genkey', bootstrap=True))
    header_key = base64.b64encode(secrets.token_bytes(32)).decode('ascii')
    template = (PROJECT_DIR / 'server.conf.example').read_text(encoding='utf-8')
    interface = PEER_SECTION.split(template, maxsplit=1)[0].rstrip()
    contents = interface.replace('SERVER_PRIVATE_KEY', private_key)
    contents = contents.replace('SHARED_HEADER_PROTECTION_KEY', header_key)
    _write_private(SERVER_CONFIG, f'{contents}\n')
    return SERVER_CONFIG


def _client_address(server: str) -> ipaddress.IPv4Address:
    assigned = [
        ipaddress.ip_network(cidr.strip(), strict=False)
        for field in ALLOWED_IPS.findall(server)
        for cidr in field.split(',')
    ]
    for address in VPN_ADDRESS.network.hosts():
        if address != VPN_ADDRESS.ip and all(address not in network for network in assigned):
            return address
    raise GeneratorError(f'No free client address in {VPN_ADDRESS.network}.')


def _public_port() -> str:
    services = json.loads(_run('docker', 'compose', 'config', '--format', 'json'))['services']
    for port in services[SERVICE]['ports']:
        if port['target'] == INTERNAL_PORT and port['protocol'] == 'udp':
            return str(port['published'])
    raise GeneratorError(f'Compose does not publish UDP port {INTERNAL_PORT}.')


def _client_config(server: str, address: ipaddress.IPv4Address, endpoint: str, private_key: str, backend: str) -> str:
    template = (PROJECT_DIR / 'client.conf.example').read_text(encoding='utf-8')
    config = _read_config(template)
    interface = config['Interface']
    for field in tuple(interface):
        if field not in CLIENT_INTERFACE_FIELDS:
            del interface[field]

    server_fields = _server_interface(server)
    interface.update((key, value) for key, value in server_fields.items() if key.lower() not in SERVER_ONLY_FIELDS)
    interface['Address'] = f'{address}/32'
    interface['PrivateKey'] = private_key
    server_key = _key(next((value for key, value in server_fields.items() if key.lower() == 'privatekey'), ''))
    config['Peer']['PublicKey'] = _key(_awg(backend, 'pubkey', input_text=server_key + '\n'))
    config['Peer']['Endpoint'] = endpoint
    result = io.StringIO()
    config.write(result)
    return result.getvalue()


def _add_client(name: str, host: str, backend: str) -> Path:
    if not SERVER_CONFIG.exists():
        raise GeneratorError('Run init-server.sh first.')

    CLIENTS_DIR.mkdir(exist_ok=True)
    profile = CLIENTS_DIR / f'{name}.conf'
    pending = CLIENTS_DIR / f'.{name}.pending'
    marker = f'# Client: {name}'
    current = SERVER_CONFIG.read_text(encoding='utf-8')
    peer_exists = marker in current.splitlines()
    if profile.exists() or (peer_exists and not pending.exists()):
        raise GeneratorError(f'Client {name} already exists.')

    if not peer_exists:
        address = _client_address(current)
        endpoint = f'{host}:{_public_port()}'
        private_key = _key(_awg(backend, 'genkey'))
        public_key = _key(_awg(backend, 'pubkey', input_text=private_key + '\n'))
        _write_private(pending, _client_config(current, address, endpoint, private_key, backend))
        peer = f'{marker}\n[Peer]\nPublicKey = {public_key}\nAllowedIPs = {address}/32\n'
        _write_private(SERVER_CONFIG, f'{current.rstrip()}\n\n{peer}')

    if backend == COMPOSE_BACKEND:
        _awg(backend, 'syncconf', INTERFACE, '/config/server.conf')
    os.replace(pending, profile)
    return profile


def _client_name(value: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,14}', value):
        raise argparse.ArgumentTypeError('Use 1 to 15 letters, digits, underscores, or hyphens, starting with a letter or digit.')
    return value


def _server_host(value: str) -> str:
    if len(value) > 253 or not all(
        re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
        for label in value.removesuffix('.').split('.')
    ):
        raise argparse.ArgumentTypeError('Specify an IPv4 address or DNS name without a port.')
    return value


def _awg_backend(value: str) -> str:
    if value == COMPOSE_BACKEND:
        return value
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise argparse.ArgumentTypeError(f'Expected compose or an executable awg path. Cannot execute {path}.')
    return str(path)


awg_options = argparse.ArgumentParser(add_help=False)
awg_options.add_argument('--awg', required=True, type=_awg_backend, metavar='compose|PATH',
                         help='Use Compose or use a local awg executable to generate files offline.')
parser = argparse.ArgumentParser(description='Generate AmneziaWG server and client configurations.')
commands = parser.add_subparsers(dest='command', required=True)
commands.add_parser('init-server', parents=[awg_options], help='Create the server configuration.')
add_client = commands.add_parser('add-client', parents=[awg_options], help='Register a client and create its configuration.')
add_client.add_argument('name', type=_client_name)
add_client.add_argument('host', type=_server_host, help='Public IPv4 address or DNS name of the VPS.')


def main() -> int:
    arguments = parser.parse_args()
    os.umask(0o077)
    try:
        DATA_DIR.mkdir(exist_ok=True)
        with (DATA_DIR / '.generator.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if arguments.command == 'init-server':
                result = _init_server(arguments.awg)
            else:
                result = _add_client(arguments.name, arguments.host, arguments.awg)
        print(result)
    except (GeneratorError, OSError, configparser.Error, ValueError, KeyError) as error:
        print(KEY_PATTERN.sub('<key hidden>', str(error)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
