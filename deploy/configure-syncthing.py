"""Prepare HomeLab's isolated Syncthing instance, before starting it."""

import argparse
import ipaddress
import os
import re
import secrets
import subprocess
from copy import deepcopy
from pathlib import Path
from xml.etree import ElementTree as XML


FOLDER = 'homelab-projects'


def device_id(value):
    if not re.fullmatch(r'[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}', value):
        raise argparse.ArgumentTypeError('Expected a Syncthing device ID')
    return value


def save(config, path):
    pending = path.with_suffix('.pending')
    with open(pending, 'xb', opener=private_open) as out:
        config.write(out, encoding='utf-8', xml_declaration=True)
    pending.replace(path)


def private_open(name, flags):
    return os.open(name, flags, 0o600)


def initialize(home, binary, gui_port):
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (home / 'config.xml').exists():
        raise SystemExit('This Syncthing configuration already exists.')
    password = secrets.token_urlsafe(24)
    subprocess.run([str(binary), 'generate', '--home', str(home), '--no-port-probing',
                    '--gui-user', 'homelab', '--gui-password=-'],
                   input=password + '\n', text=True, check=True, stdout=subprocess.DEVNULL)
    with open(home / 'gui-password', 'x', opener=private_open, encoding='utf-8') as out:
        out.write(password + '\n')
    config_path = home / 'config.xml'
    config = XML.parse(config_path)
    root = config.getroot()
    for folder in root.findall('folder'):
        if folder.get('id') != 'default':
            raise SystemExit('Unexpected Syncthing folder in new configuration.')
        root.remove(folder)
    root.find('gui/address').text = f'127.0.0.1:{gui_port}'
    options = root.find('options')
    for key in ('globalAnnounceEnabled', 'localAnnounceEnabled', 'relaysEnabled', 'natEnabled', 'crashReportingEnabled'):
        option = options.find(key)
        if option is None:
            option = XML.SubElement(options, key)
        option.text = 'false'
    options.find('urAccepted').text = '-1'
    save(config, config_path)
    result = subprocess.check_output([str(binary), 'device-id', '--home', str(home)], text=True)
    print(device_id(result.strip().splitlines()[-1]))


def pair(home, path, own, peer, remote, listen):
    config_path = home / 'config.xml'
    config = XML.parse(config_path)
    root = config.getroot()
    if {item.get('id') for item in root.findall('device')} != {own} or root.findall('folder'):
        raise SystemExit('Expected an unpaired HomeLab Syncthing instance.')
    if path.exists() and any(path.iterdir()):
        raise SystemExit('Choose an empty folder for the first sync.')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    item = deepcopy(root.find('defaults/device'))
    item.set('id', peer)
    item.set('name', 'HarshyPi' if remote else 'Windows')
    item.find('address').text = f'tcp://{remote}:22000' if remote else 'dynamic'
    root.append(item)
    folder = deepcopy(root.find('defaults/folder'))
    folder.attrib.update(id=FOLDER, label='Shared Projects', path=str(path), type='sendreceive')
    for device in folder.findall('device'):
        folder.remove(device)
    for identity in (own, peer):
        XML.SubElement(folder, 'device', id=identity)
    root.append(folder)
    options = root.find('options')
    for address in options.findall('listenAddress'):
        options.remove(address)
    XML.SubElement(options, 'listenAddress').text = f'tcp://{listen}:22000'
    save(config, config_path)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('home', type=Path)
    init.add_argument('binary', type=Path)
    init.add_argument('--gui-port', type=int, default=8384)
    setup = commands.add_parser('pair')
    setup.add_argument('home', type=Path)
    setup.add_argument('folder', type=Path)
    setup.add_argument('local', type=device_id)
    setup.add_argument('peer', type=device_id)
    setup.add_argument('--listen', type=ipaddress.IPv4Address, required=True)
    setup.add_argument('--remote', type=ipaddress.IPv4Address)
    args = cli.parse_args()
    if args.command == 'init':
        initialize(args.home.resolve(), args.binary.resolve(), args.gui_port)
    else:
        pair(args.home.resolve(), args.folder.resolve(), args.local, args.peer, args.remote, args.listen)


if __name__ == '__main__':
    main()
