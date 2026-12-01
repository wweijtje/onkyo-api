#!/usr/bin/env python
from time import monotonic

from flask import Flask, jsonify
import eiscp

app = Flask(__name__)
app.debug = False
receiver_address = '192.168.0.162'
SOURCE_TV = 'cd,tv/cd'

@app.route('/')
def index():
    return f"Onkyo API says hello!  Receiver at {receiver_address}"

def _get_power_status(receiver:eiscp.eISCP,zone='main'):
    """
    Collects the power status

    :param receiver: receiver object
    :param zone: default 'main'
    :return:
    """
    power_result = receiver.command(f'{zone}.power=query')
    power_status = power_result[1]
    if isinstance(power_status, tuple): # main power gives standby,off
        power_status = power_status[0]

    return power_status

@app.route('/onkyo/discover', methods=['POST'])
def discover():
    # Forces to search for the receiver_address
    global receiver_address
    receivers = eiscp.eISCP.discover(timeout=5)
    print('test')
    print(receivers)
    receivers_output = []
    for r in receivers:
        receivers_output.append(
            {
                'device':r.info['model_name'],
                'host':r.host,
                'port':r.port
            }
        )
    receiver_address = receivers_output[0]['host']
    return jsonify(receivers_output)



@app.route('/onkyo/<string:zone>/status', methods=['GET'])
def get_status(zone):
    with eiscp.eISCP(receiver_address) as receiver:
        main_power_status = _get_power_status(receiver, zone=zone)

        main_volume = receiver.command(f'{zone}.volume=query')[1]
        main_source = receiver.command(f'{zone}.source=query')[1]
        if isinstance(main_source, tuple):
            main_source = ','.join(main_source)

    return jsonify(
    {
      "status": {
        f"{zone}": {
            "status": main_power_status,
            "volume": volume_output(main_volume),
            "source": source_output(main_source)
        }
      }
    })

@app.route('/onkyo/<string:zone>/power/<string:status>', methods=['POST'])
def set_power(zone, status):
    if zone != 'main' and zone != 'zone2':
        return 'unknown zone', 400
    if status != 'on' and status != 'standby':
        return 'unknown status', 400
    print(f'Received {zone}.power={status}')
    receiver = eiscp.eISCP(receiver_address)
    receiver.command(f'{zone}.power={status}')
    receiver.disconnect()
    return get_status(zone)

@app.route('/onkyo/<string:zone>/volume/<int:level>', methods=['POST'])
def set_volume(zone, level):
    if zone != 'main' and zone != 'zone2':
        return 'unknown zone', 400
    if level < 0: level = 0
    if level > 100: level = 100

    with eiscp.eISCP(receiver_address) as receiver:
        receiver.command(zone + '.volume=' + str(level))

    return jsonify(
    {
        "zone": zone,
        "volume": level
    })

def _wait_for(receiver:eiscp.eISCP, matches, timeout=8.0):
    """
    Reads the messages the receiver sends until one satisfies `matches`

    :param receiver: receiver object
    :param matches: function taking a raw ISCP message (e.g. 'NLT0E1...') and returning True if it is the one awaited
    :param timeout: seconds to wait
    :return: the matching message, or None on timeout
    """
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        message = receiver.get(0.2)
        if message:
            print(f"<- {message}")
            if matches(message):
                return message
    return None

def _send_and_wait(receiver:eiscp.eISCP, command, matches, timeout=60.0, attempts=1):
    """
    Sends a raw ISCP command and waits until the receiver confirms it reached the expected state.
    The receiver can take a long time to react (TuneIn is loaded from the internet), so be generous with `timeout`.
    Only raise `attempts` for commands that are safe to repeat: NLSI selects by index in whatever menu is
    showing, so a late duplicate would pick the wrong item.

    :return: the confirming message, or None if all attempts failed
    """
    for _ in range(attempts):
        while receiver.get(False): # Drop stale messages so they can't be mistaken for confirmation
            pass
        print(f"-> {command}")
        receiver.send(command)
        message = _wait_for(receiver, matches, timeout)
        if message:
            return message
    return None

@app.route('/onkyo/<string:zone>/tunein/<int:preset>', methods=['POST'])
def set_tunein_preset(zone, preset):
    """
    Moves through the menu and activates the tunein preset

    Assumes the device is already on.

    :param zone:
    :param preset:
    :return:
    """
    if zone != 'main':
        return 'unknown zone', 400

    with eiscp.eISCP(receiver_address) as receiver:
        # Check if the power is on, if not turn on the device. Querying, powering on, setting the volume
        # and selecting the input can be repeated safely, so these steps are retried when unanswered.
        power = _send_and_wait(receiver, "PWRQSTN", lambda m: m.startswith('PWR'), timeout=15, attempts=3)
        if not power:
            return 'receiver did not report its power status', 504
        if power[3:] == '00': # standby
            if not _send_and_wait(receiver, "PWR01", lambda m: m == 'PWR01', timeout=30, attempts=2):
                return 'receiver did not power on', 504

        # Sets a default volume
        if not _send_and_wait(receiver, eiscp.core.command_to_iscp(f'{zone}.volume=80'),
                              lambda m: m.startswith('MVL'), timeout=15, attempts=3):
            return 'receiver did not accept the volume', 504
        # Set to NET
        if not _send_and_wait(receiver, "SLI2B", lambda m: m == 'SLI2B', timeout=15, attempts=3):
            return 'receiver did not switch to NET', 504

        # Each step is only considered done when the receiver reports the menu we expect.
        # NLT = list title info: [3:5] service type, [6] layer info (1 = service top)
        # Set to Tunein (works from any menu, so it may be repeated)
        if not _send_and_wait(receiver, "NSV0E0",
                              lambda m: m.startswith('NLT') and m[3:5] == '0E' and m[6] == '1',
                              timeout=45, attempts=2):
            return 'receiver did not open the TuneIn menu', 504
        # My presets (one layer deeper than the TuneIn top menu)
        if not _send_and_wait(receiver, "NLSI00001",
                              lambda m: m.startswith('NLT') and m[3:5] == '0E' and m[6] != '1'):
            return 'receiver did not open the TuneIn presets menu', 504
        # Set preset; playing shows as an NLT with UI type 2 (playview) or NST with play status 'P'
        if not _send_and_wait(receiver, f"NLSI{preset:05}",
                              lambda m: (m.startswith('NLT') and m[3:5] == '0E' and m[5] == '2')
                                        or (m.startswith('NST') and m[3] == 'P')):
            return 'receiver did not start playing the preset', 504

    return jsonify(
    {
        "zone": zone,
        "preset": preset
    })


def volume_output(volume):
    return volume if volume != 'N/A' else 0

def source_output(source):
    if source == SOURCE_TV:
        return 'tv'
    else:
        return source

app.run(host='0.0.0.0', port=8080)
