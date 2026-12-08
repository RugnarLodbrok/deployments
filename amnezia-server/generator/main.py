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
SERVICE = 'amneziawg'
COMPOSE_BACKEND = 'compose'
INTERFACE = 'awg0'
VPN_ADDRESS = ipaddress.IPv4Interface('10.66.66.1/24')
INTERNAL_PORT = 51820
SHARED_INTERFACE_FIELDS = (
    'S1', 'S2', 'S3', 'S4', 'H1', 'H2', 'H3', 'H4', 'HeaderProtectionKey', 'RandomTrailers',
)
KEY_PATTERN = re.compile(r'[A-Za-z0-9+/]{43}=')
PEER_SECTION = re.compile(r'^\s*\[Peer]\s*$', re.IGNORECASE | re.MULTILINE)
SECTION_START = re.compile(r'^(?:[ \t]*(?:#[^\n]*)?\n)*[ \t]*\[', re.MULTILINE)
CLIENT_MARKER = '# Client: '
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


def _public_host() -> str:
    environment = _run('docker', 'compose', 'config', '--environment')
    prefix = 'PUBLIC_IP='
    host = next((line.removeprefix(prefix) for line in environment.splitlines() if line.startswith(prefix)), '')
    if not host:
        raise GeneratorError('Set PUBLIC_IP in .env to the public IPv4 address or DNS name of the server.')
    if len(host) > 253 or not all(
        re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
        for label in host.removesuffix('.').split('.')
    ):
        raise GeneratorError('PUBLIC_IP must be an IPv4 address or DNS name without a port.')
    return host


def _public_port() -> str:
    services = json.loads(_run('docker', 'compose', 'config', '--format', 'json'))['services']
    for port in services[SERVICE]['ports']:
        if port['target'] == INTERNAL_PORT and port['protocol'] == 'udp':
            return str(port['published'])
    raise GeneratorError(f'Compose does not publish UDP port {INTERNAL_PORT}.')


def _client_config(
    server: str,
    address: ipaddress.IPv4Address,
    endpoint: str,
    private_key: str,
    preshared_key: str,
    backend: str,
) -> str:
    template = (PROJECT_DIR / 'client.conf.example').read_text(encoding='utf-8')
    config = _read_config(template)
    interface = config['Interface']
    server_fields = {key.lower(): value for key, value in _server_interface(server).items()}
    for field in SHARED_INTERFACE_FIELDS:
        value = server_fields.get(field.lower())
        if value is None:
            interface.pop(field, None)
        else:
            interface[field] = value
    interface['Address'] = f'{address}/32'
    interface['PrivateKey'] = private_key
    server_key = _key(server_fields.get('privatekey', ''))
    peer = config['Peer']
    peer['PublicKey'] = _key(_awg(backend, 'pubkey', input_text=server_key + '\n'))
    peer['PresharedKey'] = preshared_key
    peer['Endpoint'] = endpoint
    result = io.StringIO()
    config.write(result)
    return result.getvalue().rstrip('\n')


def _add_client(name: str, backend: str) -> str:
    if not SERVER_CONFIG.exists():
        raise GeneratorError('Run init-server.sh first.')

    marker = CLIENT_MARKER + name
    current = SERVER_CONFIG.read_text(encoding='utf-8')
    if marker in current.splitlines():
        raise GeneratorError(f'Client {name} already exists.')

    address = _client_address(current)
    endpoint = f'{_public_host()}:{_public_port()}'
    private_key = _key(_awg(backend, 'genkey'))
    public_key = _key(_awg(backend, 'pubkey', input_text=private_key + '\n'))
    preshared_key = _key(_awg(backend, 'genpsk'))
    profile = _client_config(current, address, endpoint, private_key, preshared_key, backend)
    peer = (
        f'{marker}\n[Peer]\nPublicKey = {public_key}\n'
        f'PresharedKey = {preshared_key}\nAllowedIPs = {address}/32\n'
    )
    _write_private(SERVER_CONFIG, f'{current.rstrip()}\n\n{peer}')

    if backend == COMPOSE_BACKEND:
        try:
            _awg(backend, 'syncconf', INTERFACE, '/config/server.conf')
        except (GeneratorError, OSError):
            _write_private(SERVER_CONFIG, current)
            raise
    return profile


def _revoke_client(name: str) -> Path:
    if not SERVER_CONFIG.exists():
        raise GeneratorError('Run init-server.sh first.')

    current = SERVER_CONFIG.read_text(encoding='utf-8')
    marker = re.escape(CLIENT_MARKER + name)
    peer = re.search(rf'^(?:[ \t]*\n)*{marker}[ \t]*\n[ \t]*\[(?i:Peer)\][ \t]*(?:\n|\Z)', current, re.MULTILINE)
    if peer is None:
        raise GeneratorError(f'Client {name} was not found in the server configuration.')

    next_section = SECTION_START.search(current, peer.end())
    end = next_section.start() if next_section else len(current)
    _write_private(SERVER_CONFIG, current[:peer.start()] + current[end:])
    return SERVER_CONFIG


def _client_name(value: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,14}', value):
        raise argparse.ArgumentTypeError('Use 1 to 15 letters, digits, underscores, or hyphens, starting with a letter or digit.')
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
add_client = commands.add_parser('add-client', parents=[awg_options], help='Register a client and print its configuration.')
add_client.add_argument('name', type=_client_name)
revoke_client = commands.add_parser('revoke-client', help='Remove a client from the saved server configuration.')
revoke_client.add_argument('name', type=_client_name)


def main() -> int:
    arguments = parser.parse_args()
    os.umask(0o077)
    try:
        DATA_DIR.mkdir(exist_ok=True)
        with (DATA_DIR / '.generator.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if arguments.command == 'init-server':
                result = _init_server(arguments.awg)
            elif arguments.command == 'add-client':
                result = _add_client(arguments.name, arguments.awg)
            else:
                result = _revoke_client(arguments.name)
        print(result)
    except (GeneratorError, OSError, configparser.Error, ValueError, KeyError) as error:
        print(KEY_PATTERN.sub('<key hidden>', str(error)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
