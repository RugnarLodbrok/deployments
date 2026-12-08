import argparse
import base64
import configparser
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


GENERATOR_DIR = Path(__file__).resolve().parent
PROJECT_DIR = GENERATOR_DIR.parent
DATA_DIR = PROJECT_DIR / 'data'
SERVER_CONFIG = DATA_DIR / 'server.conf'
ENV_FILE = PROJECT_DIR / '.env'
TEMPLATE_DIR = PROJECT_DIR / 'templates'
I1_FILE = GENERATOR_DIR / 'i1.json'
SERVICE = 'amneziawg'
COMPOSE_BACKEND = 'compose'
INTERFACE = 'awg0'
VPN_ADDRESS = ipaddress.IPv4Interface('10.66.66.1/24')
INTERNAL_PORT = 51820
DEFAULT_PUBLIC_PORT = '123'
ROUTE_PROBE = ('192.0.2.1', 9)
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
        return _run('docker', 'compose', '--env-file', os.devnull, 'run', '--rm', '-T',
                    '--entrypoint', 'awg', SERVICE, *arguments)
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


def _update_server_config(current: str, updated: str, backend: str) -> None:
    _write_private(SERVER_CONFIG, updated)
    if backend == COMPOSE_BACKEND:
        try:
            _awg(backend, 'syncconf', INTERFACE, '/config/server.conf')
        except (GeneratorError, OSError):
            _write_private(SERVER_CONFIG, current)
            raise


def _read_config(contents: str) -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#',))
    config.optionxform = str
    config.read_string(contents)
    return config


def _server_interface(contents: str) -> configparser.SectionProxy:
    return _read_config(PEER_SECTION.split(contents, maxsplit=1)[0])['Interface']


def _i1_by_port() -> dict[str, str]:
    ports = json.loads(I1_FILE.read_text(encoding='utf-8'))
    if not isinstance(ports, dict) or not ports:
        raise GeneratorError(f'Expected a non-empty port-to-I1 mapping in {I1_FILE.name}.')
    for port, i1 in ports.items():
        if not re.fullmatch(r'[1-9][0-9]{0,4}', port) or int(port) > 65535:
            raise GeneratorError(f'Invalid port {port!r} in {I1_FILE.name}.')
        if not isinstance(i1, str) or not i1.strip() or i1.splitlines() != [i1]:
            raise GeneratorError(f'Invalid I1 value for port {port} in {I1_FILE.name}.')
    return ports


def _guess_public_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(ROUTE_PROBE)  # UDP connect selects a route without sending a packet.
            address = ipaddress.IPv4Address(route.getsockname()[0])
    except OSError:
        return ''
    return str(address) if address.is_global else ''


def _is_valid_host(host: str) -> bool:
    return len(host) <= 253 and all(
        re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
        for label in host.removesuffix('.').split('.')
    )


def _ask_public_host() -> str:
    default = _guess_public_ip()
    prompt = f'Public IPv4 address or DNS name [{default}]' if default else 'Public IPv4 address or DNS name'
    while True:
        host = input(f'{prompt}: ').strip() or default
        if _is_valid_host(host):
            return host
        print('Enter a public IPv4 address or DNS name without a port.', file=sys.stderr)


def _ask_public_port(ports: dict[str, str]) -> str:
    choices = ', '.join(ports)
    default = DEFAULT_PUBLIC_PORT if DEFAULT_PUBLIC_PORT in ports else ''
    prompt = f'Public UDP port ({choices})'
    if default:
        prompt += f' [{default}]'
    while True:
        port = input(f'{prompt}: ').strip() or default
        if port in ports:
            return port
        print(f'Choose a UDP port from {I1_FILE.name}: {choices}.', file=sys.stderr)


def _init_server(backend: str) -> str:
    ports = _i1_by_port()
    host = _ask_public_host()
    port = _ask_public_port(ports)

    if not SERVER_CONFIG.exists():
        private_key = _key(_awg(backend, 'genkey', bootstrap=True))
        header_key = base64.b64encode(secrets.token_bytes(32)).decode('ascii')
        template = (TEMPLATE_DIR / 'server.conf.example').read_text(encoding='utf-8')
        interface = PEER_SECTION.split(template, maxsplit=1)[0].rstrip()
        contents = interface.replace('SERVER_PRIVATE_KEY', private_key)
        contents = contents.replace('SHARED_HEADER_PROTECTION_KEY', header_key)
        _write_private(SERVER_CONFIG, f'{contents}\n')
    _write_private(ENV_FILE, f'PUBLIC_IP={host}\nAWG_PORT={port}\n')
    return f'\nSAVED: {SERVER_CONFIG.relative_to(PROJECT_DIR)}\nSAVED: {ENV_FILE.relative_to(PROJECT_DIR)}'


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
    if not _is_valid_host(host):
        raise GeneratorError('Run init-server.sh to set PUBLIC_IP to an IPv4 address or DNS name without a port.')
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
    i1: str,
    private_key: str,
    preshared_key: str,
    backend: str,
) -> str:
    template = (TEMPLATE_DIR / 'client.conf.example').read_text(encoding='utf-8')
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
    interface['I1'] = i1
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
    host = _public_host()
    port = _public_port()
    i1 = _i1_by_port().get(port)
    if i1 is None:
        raise GeneratorError(f'No I1 for UDP port {port} in {I1_FILE.name}. Run init-server.sh to choose a supported port.')
    endpoint = f'{host}:{port}'
    private_key = _key(_awg(backend, 'genkey'))
    public_key = _key(_awg(backend, 'pubkey', input_text=private_key + '\n'))
    preshared_key = _key(_awg(backend, 'genpsk'))
    profile = _client_config(current, address, endpoint, i1, private_key, preshared_key, backend)
    peer = (
        f'{marker}\n[Peer]\nPublicKey = {public_key}\n'
        f'PresharedKey = {preshared_key}\nAllowedIPs = {address}/32\n'
    )
    _update_server_config(current, f'{current.rstrip()}\n\n{peer}', backend)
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
    _update_server_config(current, current[:peer.start()] + current[end:], COMPOSE_BACKEND)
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
awg_options.add_argument('--awg', default=COMPOSE_BACKEND, type=_awg_backend, metavar='compose|PATH',
                         help='Use Compose or use a local awg executable to generate files offline.')
parser = argparse.ArgumentParser(description='Generate AmneziaWG server and client configurations.')
commands = parser.add_subparsers(dest='command', required=True)
commands.add_parser('init-server', parents=[awg_options], help='Choose a public address and port and configure the server.')
add_client = commands.add_parser('add-client', parents=[awg_options], help='Register a client and print its configuration.')
add_client.add_argument('name', type=_client_name)
revoke_client = commands.add_parser('revoke-client', help='Remove a client from the server configuration.')
revoke_client.add_argument('name', type=_client_name)


def main() -> int:
    arguments = parser.parse_args()
    os.umask(0o077)
    try:
        DATA_DIR.mkdir(exist_ok=True)
        if arguments.command == 'init-server':
            result = _init_server(arguments.awg)
        elif arguments.command == 'add-client':
            result = _add_client(arguments.name, arguments.awg)
        else:
            result = _revoke_client(arguments.name)
        print(result)
    except EOFError:
        print('Server setup cancelled before an address and port were selected.', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except (GeneratorError, OSError, configparser.Error, ValueError, KeyError) as error:
        print(KEY_PATTERN.sub('<key hidden>', str(error)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
