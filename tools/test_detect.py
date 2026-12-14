#!/usr/bin/env python3
"""
Tests for the intrusion detection (assets/engine/detect.py), standard library only.

Each test builds a capture with exact timestamps, replays it through the engine
(5 s windows follow the capture's clock) and reads the `events` table.

    python3 tools/test_detect.py
"""

import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'projects', 'Sentinel', 'src', 'assets', 'engine'))
sys.path.insert(0, HERE)
import detect  # noqa: E402
import dot11  # noqa: E402
import engine  # noqa: E402
from selftest import radiotap, mac, ie  # noqa: E402

T0 = 1800000000.0
HOME = '02:10:00:00:00:01'
TWIN = '0a:66:00:00:00:09'
OTHER = '0e:77:00:00:00:05'
CLIENT = 'da:00:00:00:00:42'
SUITE = {'psk': 2, 'sae': 8}


def rsn(akms, mfpc=False, mfpr=False):
    caps = (0x80 if mfpc else 0) | (0x40 if mfpr else 0)
    body = struct.pack('<H', 1) + b'\x00\x0f\xac\x04' + struct.pack('<H', 1) + b'\x00\x0f\xac\x04'
    body += struct.pack('<H', len(akms)) + b''.join(b'\x00\x0f\xac' + bytes([SUITE[a]]) for a in akms)
    return ie(48, body + struct.pack('<H', caps))


SECURITY_IE = {
    'transition': lambda: rsn(['psk', 'sae'], mfpc=True),
    'wpa2': lambda: rsn(['psk']),
    'wpa3': lambda: rsn(['sae'], mfpc=True, mfpr=True),
    'open': lambda: b'',
}


def mgmt(subtype, bssid, ssid, ch, sec='transition', extra=b'', dst='ff:ff:ff:ff:ff:ff'):
    fc = bytes([subtype << 4, 0])
    hdr = fc + b'\x00\x00' + mac(dst) + mac(bssid) + mac(bssid) + b'\x00\x00'
    privacy = sec != 'open'
    raw_ssid = ssid if isinstance(ssid, bytes) else ssid.encode()
    body = b'\x00' * 8 + struct.pack('<HH', 100, 0x0411 if privacy else 0x0401)
    body += ie(0, raw_ssid) + ie(1, b'\x8c\x12\x98\x24\xb0\x48\x60\x6c') + ie(3, bytes([ch]))
    body += SECURITY_IE[sec]() + extra
    freq = 2407 + 5 * ch if ch <= 14 else 5000 + 5 * ch
    return radiotap(freq, -50) + hdr + body


def beacon(bssid, ssid, ch, sec='transition', extra=b''):
    return mgmt(8, bssid, ssid, ch, sec, extra)


def probe_resp(bssid, ssid, ch, sec='transition'):
    return mgmt(5, bssid, ssid, ch, sec, dst='02:cc:00:00:00:01')


def deauth(bssid, dst, ch=6):
    hdr = b'\xc0\x00\x00\x00' + mac(dst) + mac(bssid) + mac(bssid) + b'\x00\x00'
    return radiotap(2407 + 5 * ch, -55) + hdr + struct.pack('<H', 7)


def fingerprint(frame):
    return dot11.parse_frame(frame).info['fingerprint']


class Capture(object):
    """A list of (timestamp, frame), written as a radiotap pcap."""

    def __init__(self):
        self.frames = []

    def add(self, ts, frame):
        self.frames.append((ts, frame))

    def every(self, start, end, step, make):
        t = start
        while t < end - 1e-9:
            self.add(t, make(t))
            t += step

    def write(self, path):
        with open(path, 'wb') as fh:
            fh.write(struct.pack('<IHHiIII', 0xa1b2c3d4, 2, 4, 0, 0, 65535, 127))
            for ts, fr in sorted(self.frames, key=lambda x: x[0]):
                fh.write(struct.pack('<IIII', int(ts), int(round((ts % 1) * 1e6)) % 1000000, len(fr), len(fr)))
                fh.write(fr)


class DetectBase(unittest.TestCase):
    """Helpers shared by the test classes below (no test here)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, 'sentinel.db')
        self.mine_path = os.path.join(self.dir, 'my_networks.json')

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def mark(self, bssid=HOME, ssid='Home', sec='transition', ch=6, pmf='capable'):
        """Write my_networks.json the way set_my_network does."""
        security = {'transition': 'WPA3-Transition', 'wpa2': 'WPA2-PSK', 'wpa3': 'WPA3-SAE', 'open': 'Open'}[sec]
        clean = dot11.clean_ssid(ssid if isinstance(ssid, str) else ssid.decode('utf-8', 'replace'))
        entry = {'bssid': bssid, 'ssid': clean, 'added_at': T0,
                 'baseline': {'security': security, 'pmf': pmf, 'channels': [ch],
                              'fingerprints': [fingerprint(beacon(bssid, ssid, ch, sec))]}}
        try:
            with open(self.mine_path) as fh:
                data = json.load(fh)
        except IOError:
            data = {'version': 1, 'networks': []}
        data['networks'].append(entry)
        with open(self.mine_path, 'w') as fh:
            json.dump(data, fh)

    def home(self, cap, start=T0, end=T0 + 30, sec='transition', ssid='Home', extra=b''):
        """The user's access point, one beacon every 0.5 s."""
        cap.every(start, end, 0.5, lambda t: beacon(HOME, ssid, 6, sec, extra))

    def run_capture(self, cap, local=(), track_clients=False, patch=None, mine_only=True):
        path = os.path.join(self.dir, 'capture-%d.pcap' % len(os.listdir(self.dir)))
        cap.write(path)
        e = engine.Engine(self.db, track_clients=track_clients, local_bssids=set(local),
                          my_networks_path=self.mine_path, alerts_mine_only=mine_only)
        if patch:
            patch(e)
        e.run_pcap(path)
        e.conn.close()
        return self.events()

    def events(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute('SELECT * FROM events ORDER BY id')]
        conn.close()
        return rows

    def kinds(self, events):
        return [(e['kind'], e['severity']) for e in events]


class DetectTest(DetectBase):


    def test_no_events_on_quiet_capture(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 11, 'wpa2'))
        cap.every(T0 + 0.25, T0 + 30, 0.5, lambda t: beacon('0e:77:00:00:00:06', 'Cafe', 1, 'open'))
        self.assertEqual(self.run_capture(cap), [])

    def test_evil_twin_same_ssid_other_bssid(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'transition'))
        self.assertEqual(self.kinds(self.run_capture(cap)), [('evil_twin', 'high')])

    def test_evil_twin_weaker_security_is_critical(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        events = self.run_capture(cap)
        self.assertEqual(self.kinds(events), [('evil_twin', 'critical')])
        self.assertEqual(events[0]['bssid'], TWIN)
        self.assertIn('"Home"', events[0]['title'])

    def test_evil_twin_needs_three_frames(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.add(T0 + 11, beacon(TWIN, 'Home', 11, 'open'))
        self.assertEqual(self.run_capture(cap), [])

    def test_my_ap_conflict_same_window(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        # A second device spoofs the BSSID with an open network: both in the same windows
        cap.every(T0 + 10.25, T0 + 20, 0.5, lambda t: beacon(HOME, 'Home', 6, 'open'))
        self.assertEqual(self.kinds(self.run_capture(cap)), [('my_ap_conflict', 'critical')])

    def test_my_ap_downgrade_needs_two_windows(self):
        self.mark()
        cap = Capture()
        self.home(cap, T0, T0 + 20)
        self.home(cap, T0 + 20, T0 + 25, sec='open')          # exactly one window
        self.home(cap, T0 + 25, T0 + 40)
        self.assertEqual(self.run_capture(cap), [])

        os.unlink(self.db)
        cap = Capture()
        self.home(cap, T0, T0 + 20)
        self.home(cap, T0 + 20, T0 + 30, sec='open')          # two windows
        self.home(cap, T0 + 30, T0 + 40)
        self.assertEqual(self.kinds(self.run_capture(cap)), [('my_ap_downgrade', 'critical')])

    def test_my_ap_changed_is_medium(self):
        self.mark()
        cap = Capture()
        self.home(cap, T0, T0 + 20)
        self.home(cap, T0 + 20, T0 + 40, extra=ie(221, b'\x00\x50\xf2\x04\x10\x4a\x00\x01\x10'))
        self.assertEqual(self.kinds(self.run_capture(cap)), [('my_ap_changed', 'medium')])

    def test_my_ap_channel_needs_three_windows(self):
        self.mark()
        cap = Capture()
        self.home(cap, T0, T0 + 10)
        cap.every(T0 + 10, T0 + 30, 0.5, lambda t: beacon(HOME, 'Home', 11, 'transition'))
        self.assertEqual(self.kinds(self.run_capture(cap)), [('my_ap_channel', 'info')])

    def test_deauth_flood_thresholds(self):
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for i in range(9):
            cap.add(T0 + 1 + i * 0.1, deauth(OTHER, CLIENT))
        self.assertEqual(self.run_capture(cap, mine_only=False), [])

        os.unlink(self.db)
        cap.add(T0 + 1.95, deauth(OTHER, CLIENT))
        self.assertEqual(self.kinds(self.run_capture(cap, mine_only=False)), [('deauth_flood', 'medium')])

    def test_deauth_flood_severity_follows_ownership(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for i in range(12):
            cap.add(T0 + 11 + i * 0.1, deauth(HOME, CLIENT))
            cap.add(T0 + 11.05 + i * 0.1, deauth(OTHER, CLIENT))
        found = sorted((e['bssid'], e['severity']) for e in self.run_capture(cap, mine_only=False))
        self.assertEqual(found, [(HOME, 'high'), (OTHER, 'medium')])
        os.unlink(self.db)
        found = sorted((e['bssid'], e['severity']) for e in self.run_capture(cap))   # the default
        self.assertEqual(found, [(HOME, 'high')])

    def test_beacon_flood(self):
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for i in range(40):
            b = '06:ff:00:00:%02x:%02x' % (i // 256, i % 256)
            cap.add(T0 + 11 + i * 0.05, beacon(b, 'Free WiFi %d' % i, 6, 'open'))
        events = self.run_capture(cap)
        self.assertEqual(self.kinds(events), [('beacon_flood', 'high')])
        self.assertIsNone(events[0]['bssid'])
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM aps WHERE bssid LIKE '06:ff:%'").fetchone()[0], 0)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM aps').fetchone()[0], 1)
        conn.close()

    def karma_capture(self, bssid):
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        names = ['Airport', 'Hotel', 'Starbucks', 'Office', 'Library', 'Home-Guest']
        for i, n in enumerate(names):
            cap.add(T0 + 11 + i * 0.3, probe_resp(bssid, n, 6, 'open'))
        return cap

    def test_karma_ap(self):
        events = self.run_capture(self.karma_capture(TWIN))
        self.assertEqual(self.kinds(events), [('karma_ap', 'high')])
        self.assertEqual(len(json.loads(events[0]['details'])['ssids']), 6)

    def test_local_bssids_are_ignored(self):
        self.assertEqual(self.run_capture(self.karma_capture(TWIN), local={TWIN}), [])

    def test_cooldown_survives_restart(self):
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        self.run_capture(cap)
        cap = Capture()
        self.home(cap, T0 + 600, T0 + 630)
        cap.every(T0 + 610, T0 + 613, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        self.assertEqual(self.kinds(self.run_capture(cap)), [('evil_twin', 'critical')])

    def test_global_cap_keeps_room_for_my_networks(self):
        self.mark()
        cap = Capture()
        self.home(cap, T0, T0 + 130)
        for i in range(200):  # 200 karma access points, 10 per window
            b = '06:ee:00:00:%02x:%02x' % (i // 256, i % 256)
            t = T0 + 0.5 + (i // 10) * 5 + (i % 10) * 0.3
            for k in range(5):
                cap.add(t + k * 0.01, probe_resp(b, 'Lure-%d-%d' % (i, k), 6, 'open'))
        cap.every(T0 + 120, T0 + 123, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        events = self.run_capture(cap)
        kinds = [e['kind'] for e in events]
        normal = [k for k in kinds if k not in detect.PROTECTED and k != 'suppressed']
        self.assertEqual(len(normal), 60)
        self.assertEqual(kinds.count('suppressed'), 1)
        self.assertEqual(kinds.count('evil_twin'), 1)

    def test_no_client_mac_in_details(self):
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for i in range(15):
            cap.add(T0 + 11 + i * 0.1, deauth(OTHER, CLIENT))
        events = self.run_capture(cap, mine_only=False)
        self.assertEqual(len(events), 1)
        macs = set(re.findall(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}', json.dumps(events) .lower()))
        self.assertEqual(macs, {OTHER})
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM disconnections WHERE dst != '' OR src != ''").fetchone()[0], 0)
        conn.close()

    def test_detector_error_does_not_stop_engine(self):
        def broken(e):
            def boom(agg, now):
                raise RuntimeError('detector failure')
            e.detector.run = boom
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        self.assertEqual(self.run_capture(cap, patch=broken), [])
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute('SELECT beacons FROM aps').fetchone()[0], 60)
        conn.close()

    def test_ssid_is_cleaned_in_titles(self):
        nasty = 'Home\nNet‮'.encode('utf-8')
        self.mark(ssid=nasty)
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(HOME, nasty, 6))
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, nasty, 11, 'open'))
        events = self.run_capture(cap)
        self.assertEqual(self.kinds(events), [('evil_twin', 'critical')])
        title = events[0]['title']
        self.assertNotIn('\n', title)
        self.assertNotIn('‮', title)
        self.assertIn('Home·Net·', title)


    def test_command_line_reads_wids_enabled(self):
        """engine.py --pcap --settings: detection on by default, off with wids_enabled false."""
        import subprocess
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        pcap = os.path.join(self.dir, 'cli.pcap')
        cap.write(pcap)
        script = os.path.join(HERE, '..', 'projects', 'Sentinel', 'src', 'assets', 'engine', 'engine.py')
        for enabled, expected in ((False, 0), (True, 1)):
            if os.path.exists(self.db):
                os.unlink(self.db)
            settings = os.path.join(self.dir, 'settings.json')
            with open(settings, 'w') as fh:
                json.dump({'wids_enabled': enabled}, fh)
            subprocess.run([sys.executable, script, '--pcap', pcap, '--db', self.db, '--settings', settings],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(len(self.events()), expected, 'wids_enabled=%s' % enabled)

class MutedTest(DetectBase):
    """A muted alert type is recorded, but already marked as read."""

    def test_muted_kind_is_recorded_as_read(self):
        import muted
        self.mark(ch=6)
        muted.save(os.path.join(self.dir, muted.FILENAME), ['my_ap_channel'])
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(HOME, 'Home', 6 if t < T0 + 10 else 11))
        events = [e for e in self.run_capture(cap) if e['kind'] == 'my_ap_channel']
        self.assertTrue(events)
        self.assertTrue(all(e['acknowledged'] == 1 for e in events))

    def test_other_kinds_stay_unread(self):
        import muted
        self.mark()
        muted.save(os.path.join(self.dir, muted.FILENAME), ['my_ap_channel'])
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        events = [e for e in self.run_capture(cap) if e['kind'] == 'evil_twin']
        self.assertEqual([e['acknowledged'] for e in events], [0])

class ReportTest(DetectBase):
    """The Reports tab: one row per day, advice for your networks."""

    def test_report_after_an_imitation(self):
        import report
        import store
        self.mark(sec='wpa2')
        cap = Capture()
        self.home(cap, sec='wpa2')
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        self.run_capture(cap)
        conn = store.connect(self.db)
        report.record_day(conn, self.mine_path, now=T0 + 60)
        report.record_day(conn, self.mine_path, now=T0 + 120)          # same day: replaced
        report.record_day(conn, self.mine_path, now=T0 + 86400 + 60)   # next day: a new row
        r = report.build(conn, self.mine_path, days=7, now=T0 + 600)
        conn.close()
        self.assertEqual(r['mine']['marked'], 1)
        self.assertEqual(r['mine']['networks'][0]['ssid'], 'Home')
        codes = [f['code'] for f in r['mine']['networks'][0]['findings']]
        self.assertIn('psk_offline', codes)
        self.assertTrue(all(t['advice'] for t in r['mine']['todo']))
        self.assertEqual(r['alerts']['by_kind'].get('evil_twin'), 1)
        self.assertEqual(r['alerts']['top'][0]['severity'], 'critical')
        self.assertEqual(len(r['trend']), 1)                            # the next-day row is in the future
        self.assertEqual(r['trend'][0]['alerts'], 1)

# -- the 4-way handshake, for the PMKID bench -----------------------------------------

STA = '02:aa:00:00:00:%02x'
ATTACKER = '9e:13:37:00:00:01'          # a locally administered address, like hcxdumptool's


def assoc_req(ap, sta, ch=6):
    hdr = b'\x00\x00\x00\x00' + mac(ap) + mac(sta) + mac(ap) + b'\x00\x00'
    return radiotap(2407 + 5 * ch, -48) + hdr + struct.pack('<HH', 0x0411, 10) + ie(0, b'Home')


def eapol(ap, sta, msg, ch=6, pmkid=False, pairwise=True):
    bits = {1: 0x0080, 2: 0x0100, 3: 0x0080 | 0x0100 | 0x0040 | 0x0200 | 0x1000, 4: 0x0100 | 0x0200}[msg]
    info = bits | 0x0002 | (0x0008 if pairwise else 0)
    data = (b'\xdd\x14\x00\x0f\xac\x04' + bytes(range(1, 17))) if pmkid else (b'\x30\x14' + b'\x01' * 20 if msg == 2 else b'')
    key = struct.pack('>BHH', 2, info, 16) + b'\x00' * 8 + b'\x11' * 32 + b'\x00' * 16 + b'\x00' * 8 + b'\x00' * 8
    key += (b'\x22' * 16 if msg != 1 else b'\x00' * 16) + struct.pack('>H', len(data)) + data
    body = b'\xaa\xaa\x03\x00\x00\x00\x88\x8e' + struct.pack('>BBH', 2, 3, len(key)) + key
    if msg in (1, 3):     # access point -> device (from DS)
        hdr = b'\x88\x02\x00\x00' + mac(sta) + mac(ap) + mac(ap) + b'\x00\x00' + b'\x00\x00'
    else:                 # device -> access point (to DS)
        hdr = b'\x88\x01\x00\x00' + mac(ap) + mac(sta) + mac(ap) + b'\x00\x00' + b'\x00\x00'
    return radiotap(2407 + 5 * ch, -50) + hdr + body


class HandshakeBenchTest(DetectBase):
    """
    The bench of the PMKID rule. Normal life, including the cases that look like an attack,
    must give nothing; the attacks must be seen. A false alert is worse than a missed one.
    """

    def setUp(self):
        super(HandshakeBenchTest, self).setUp()
        self.mark(ch=6)
        self._mode = detect.PMKID_MODE

    def tearDown(self):
        detect.PMKID_MODE = self._mode
        super(HandshakeBenchTest, self).tearDown()

    def life(self, cap, end=T0 + 60, start=T0):
        """The access point beacons every 0.1 s on channel 6: Sentinel stays on that channel."""
        cap.every(start, end, 0.1, lambda t: beacon(HOME, 'Home', 6))

    def join(self, cap, t, sta, answer=True, complete=True, heard_request=True, pmkid=False):
        if heard_request:
            cap.add(t, assoc_req(HOME, sta))
        cap.add(t + 0.010, eapol(HOME, sta, 1, pmkid=pmkid))
        if answer:
            cap.add(t + 0.025, eapol(HOME, sta, 2))
            if complete:
                cap.add(t + 0.035, eapol(HOME, sta, 3))
                cap.add(t + 0.045, eapol(HOME, sta, 4))

    def observed(self, events=None):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM events WHERE kind = 'pmkid_attempt'")]
        conn.close()
        return rows

    # -- normal life: nothing --

    def test_devices_joining(self):
        cap = Capture()
        self.life(cap)
        for i in range(10):
            self.join(cap, T0 + 2 + i * 3, STA % i)
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_power_cut_everything_reconnects_at_once(self):
        cap = Capture()
        self.life(cap)
        for i in range(25):
            self.join(cap, T0 + 5 + i * 0.6, STA % i)
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_wrong_password_tried_again_and_again(self):
        cap = Capture()
        self.life(cap)
        for k in range(6):                                       # the device answers, its MIC is wrong
            self.join(cap, T0 + 2 + k * 8, STA % 1, complete=False)
            cap.add(T0 + 3 + k * 8, eapol(HOME, STA % 1, 1))      # the access point tries again
            cap.add(T0 + 3.02 + k * 8, eapol(HOME, STA % 1, 2))
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_far_device_whose_request_is_not_heard(self):
        cap = Capture()
        self.life(cap)
        for k in range(8):                                       # only the access point is audible
            self.join(cap, T0 + 2 + k * 5, STA % 2, answer=False, heard_request=False)
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_radio_left_the_channel_right_after(self):
        cap = Capture()
        for k in range(6):                                       # the hopper leaves 0.1 s after message 1
            t = T0 + 2 + k * 10
            cap.every(t - 0.5, t + 0.1, 0.1, lambda x: beacon(HOME, 'Home', 6))
            self.join(cap, t, ATTACKER, answer=False, pmkid=True)
            cap.every(t + 2.5, t + 3.0, 0.1, lambda x: beacon(OTHER, 'Neighbour', 11))
        cap.every(T0 + 70, T0 + 90, 0.1, lambda x: beacon(OTHER, 'Neighbour', 11))
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_group_key_handshake_is_ignored(self):
        cap = Capture()
        self.life(cap)
        for k in range(10):
            cap.add(T0 + 2 + k * 4, assoc_req(HOME, STA % 3))
            cap.add(T0 + 2.01 + k * 4, eapol(HOME, STA % 3, 1, pairwise=False))
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_attack_on_a_neighbour_is_not_ours_to_judge(self):
        cap = Capture()
        cap.every(T0, T0 + 60, 0.1, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for k in range(6):
            cap.add(T0 + 2 + k * 5, assoc_req(OTHER, ATTACKER))
            cap.add(T0 + 2.01 + k * 5, eapol(OTHER, ATTACKER, 1, pmkid=True))
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    def test_two_abandoned_handshakes_are_not_enough(self):
        cap = Capture()
        self.life(cap)
        for k in range(2):
            self.join(cap, T0 + 2 + k * 20, ATTACKER, answer=False, pmkid=True)
        self.assertEqual(self.observed(self.run_capture(cap)), [])

    # -- attacks: seen --

    def test_pmkid_attack_is_observed_not_alerted(self):
        cap = Capture()
        self.life(cap)
        for k in range(4):
            self.join(cap, T0 + 2 + k * 6, ATTACKER, answer=False, pmkid=True)
        self.run_capture(cap)
        rows = self.observed()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source'], 'observe')          # observation mode: no alert
        self.assertEqual(rows[0]['bssid'], HOME)
        d = json.loads(rows[0]['details'])
        self.assertGreaterEqual(d['attempts'], 3)
        self.assertTrue(d['pmkid'])
        self.assertNotIn(ATTACKER, json.dumps(rows[0]))         # no device address is kept

    def test_pmkid_attack_alerts_once_turned_on(self):
        detect.PMKID_MODE = 'alert'
        cap = Capture()
        self.life(cap)
        for k in range(4):
            self.join(cap, T0 + 2 + k * 6, ATTACKER, answer=False, pmkid=True)
        events = self.run_capture(cap)
        alerts = [e for e in events if e['kind'] == 'pmkid_attempt']
        self.assertEqual([(e['source'], e['severity']) for e in alerts], [('wids', 'high')])
        self.assertIn('trying to collect the key of your network "Home"', alerts[0]['title'])

    def test_deauth_burst_followed_by_reconnections(self):
        cap = Capture()
        self.life(cap)
        cap.every(T0 + 10, T0 + 11, 0.05, lambda t: deauth(HOME, 'ff:ff:ff:ff:ff:ff'))
        for i in range(3):
            self.join(cap, T0 + 13 + i, STA % i)
        events = self.run_capture(cap)
        burst = [e for e in events if e['kind'] == 'deauth_flood']
        self.assertEqual(len(burst), 1)
        d = json.loads(burst[0]['details'])
        self.assertEqual(d['reconnections_after'], 3)
        self.assertIn('handshake', d['note'])

    def test_joins_before_the_burst_are_not_reconnections(self):
        cap = Capture()
        self.life(cap)
        for i in range(4):                                       # normal joins well before
            self.join(cap, T0 + 2 + i, STA % i)
        cap.every(T0 + 30, T0 + 31, 0.05, lambda t: deauth(HOME, 'ff:ff:ff:ff:ff:ff'))
        cap.every(T0 + 60, T0 + 80, 0.1, lambda t: beacon(HOME, 'Home', 6))
        events = self.run_capture(cap)
        d = json.loads([e for e in events if e['kind'] == 'deauth_flood'][0]['details'])
        self.assertNotIn('reconnections_after', d)

    def test_deauth_burst_without_reconnections_is_unchanged(self):
        cap = Capture()
        self.life(cap)
        cap.every(T0 + 10, T0 + 11, 0.05, lambda t: deauth(HOME, 'ff:ff:ff:ff:ff:ff'))
        events = self.run_capture(cap)
        d = json.loads([e for e in events if e['kind'] == 'deauth_flood'][0]['details'])
        self.assertNotIn('reconnections_after', d)

class MineOnlyAndGroupingTest(DetectBase):
    """0.9.7: no alerts about the neighbours' networks; one alert per access point that changes."""

    def test_neighbour_deauth_burst_is_not_reported(self):
        cap = Capture()
        cap.every(T0, T0 + 30, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        for i in range(15):
            cap.add(T0 + 11 + i * 0.1, deauth(OTHER, CLIENT))
        self.assertEqual(self.run_capture(cap), [])

    def test_attacks_on_your_devices_are_still_reported(self):
        cap = Capture()
        for j, name in enumerate(['Airport', 'Hotel', 'Cafe', 'Library', 'Office', 'Gym']):
            cap.add(T0 + 2 + j * 0.3, beacon('0e:55:00:00:00:07', name, 6, 'open'))
        self.assertIn('karma_ap', [k for k, _ in self.kinds(self.run_capture(cap))])

    def mark_device(self, extra=b''):
        """Three networks of one access point (UniFi-style addresses), all marked."""
        nets = [('02:10:00:00:00:01', 'Home'), ('06:10:00:00:00:02', 'Guest'), ('0a:10:00:00:00:03', '')]
        for bssid, name in nets:
            self.mark(bssid=bssid, ssid=name)
        return nets

    def test_firmware_update_gives_one_alert_for_the_access_point(self):
        nets = self.mark_device()
        cap = Capture()
        extra = ie(221, b'\x00\x0b\x86\x01\x02')     # a new vendor element, as after an update
        for bssid, name in nets:
            cap.every(T0, T0 + 200, 0.5, lambda t, b=bssid, n=name: beacon(b, n, 6, 'transition', extra))
        changed = [e for e in self.run_capture(cap) if e['kind'] == 'my_ap_changed']
        self.assertEqual(len(changed), 1)
        self.assertIn('changed (3 networks', changed[0]['title'])
        self.assertIn('firmware update', changed[0]['title'])
        d = json.loads(changed[0]['details'])
        self.assertEqual(sorted(d['bssids']), sorted(b for b, _ in nets))

    def test_access_points_updated_minutes_apart_give_one_alert(self):
        nets = self.mark_device()
        other = [('02:20:00:00:00:01', 'Home'), ('06:20:00:00:00:02', 'Guest')]   # a second access point
        for bssid, name in other:
            self.mark(bssid=bssid, ssid=name)
        cap = Capture()
        extra = ie(221, b'\x00\x0b\x86\x01\x02')
        for bssid, name in nets:                                         # updated first...
            cap.every(T0, T0 + 600, 0.5, lambda t, b=bssid, n=name: beacon(b, n, 6, 'transition', extra))
        for bssid, name in other:                                        # ...this one 90 s later
            cap.every(T0, T0 + 600, 0.5, lambda t, b=bssid, n=name: beacon(
                b, n, 6, 'transition', extra if t >= T0 + 90 else b''))
        changed = [e for e in self.run_capture(cap) if e['kind'] == 'my_ap_changed']
        self.assertEqual(len(changed), 1)
        self.assertIn('2 access points, 5 networks', changed[0]['title'])

    def test_one_network_changing_keeps_the_single_alert(self):
        nets = self.mark_device()
        cap = Capture()
        extra = ie(221, b'\x00\x0b\x86\x01\x02')
        for bssid, name in nets:
            change = bssid == nets[0][0]
            cap.every(T0, T0 + 200, 0.5, lambda t, b=bssid, n=name, c=change: beacon(b, n, 6, 'transition', extra if c else b''))
        changed = [e for e in self.run_capture(cap) if e['kind'] == 'my_ap_changed']
        self.assertEqual([e['title'] for e in changed],
                         ['Your access point "Home" changed: accept its current settings if you updated it'])

class SummaryTest(DetectBase):
    """Roadmap: the small file a dashboard reads every minute."""

    def test_summary_after_an_imitation(self):
        import stat
        import summary
        self.mark()
        cap = Capture()
        self.home(cap)
        cap.every(T0 + 10, T0 + 13, 0.5, lambda t: beacon(TWIN, 'Home', 11, 'open'))
        self.run_capture(cap)
        e = engine.Engine(self.db, my_networks_path=self.mine_path,
                          summary_path=os.path.join(self.dir, 'summary.json'))
        e.write_status()
        self.assertTrue(e.write_summary())
        path = os.path.join(self.dir, 'summary.json')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertLess(os.path.getsize(path), 4096)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual(data['format'], 1)
        self.assertEqual(data['alerts']['unread_total'], 1)
        self.assertEqual(data['alerts']['unread']['critical'], 1)
        self.assertIn('your network name "Home"', data['alerts']['recent'][0]['title'])
        self.assertEqual(data['my_networks']['marked'], 1)
        self.assertAlmostEqual(data['generated_at'], __import__('time').time(), delta=60)
        # Seen within the hour, then missing a day later (the capture's own clock)
        soon = summary.build(e.conn, e.last_status, self.mine_path, now=T0 + 600)
        self.assertEqual((soon['my_networks']['seen_last_hour'], soon['my_networks']['not_seen']), (1, []))
        later = summary.build(e.conn, e.last_status, self.mine_path, now=T0 + 86400)
        self.assertEqual(later['my_networks']['not_seen'], [{'bssid': HOME, 'ssid': 'Home'}])
        e.conn.close()

    def test_summary_write_never_raises(self):
        import summary
        self.assertFalse(summary.write('/nonexistent-folder/summary.json', {'x': 1}))
        self.assertFalse(summary.write(os.path.join(self.dir, 's.json'), {'x': object()}))

    def test_replay_writes_no_summary(self):
        cap = Capture()
        cap.every(T0, T0 + 10, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        self.run_capture(cap)
        self.assertFalse(any(n.startswith('summary') for n in os.listdir(self.dir)))

class AuditP1Test(DetectBase):
    """Audit items 3.4, 4.1 and 6.1 (before the Hak5 submission)."""

    def audit(self, mine=()):
        import analysis
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return analysis.security_audit(conn, max_age=10 ** 9, now=T0 + 60, mine=set(mine))
        finally:
            conn.close()

    def test_one_forged_beacon_does_not_rewrite_security(self):
        cap = Capture()
        cap.every(T0, T0 + 4.5, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2'))
        cap.add(T0 + 4.8, beacon(OTHER, 'Neighbour', 6, 'open'))   # last frame of the window
        self.run_capture(cap)
        net = [n for n in self.audit()['networks'] if n['bssid'] == OTHER][0]
        self.assertEqual(net['security'], 'WPA2-PSK')

    def test_an_access_point_seen_once_is_not_audited_unless_yours(self):
        cap = Capture()
        cap.add(T0, beacon(OTHER, 'Passing-by', 6, 'open'))
        cap.add(T0 + 0.1, beacon(HOME, 'Home', 6, 'transition'))
        self.run_capture(cap)
        bssids = [n['bssid'] for n in self.audit(mine=[HOME])['networks']]
        self.assertEqual(bssids, [HOME])

    def test_contradictory_announcements_are_flagged(self):
        cap = Capture()
        cap.every(T0, T0 + 20, 0.5, lambda t: beacon(OTHER, 'Neighbour', 6, 'wpa2' if t < T0 + 10 else 'wpa3'))
        self.run_capture(cap)
        net = [n for n in self.audit()['networks'] if n['bssid'] == OTHER][0]
        self.assertIn('conflicting', [f['code'] for f in net['findings']])
        self.assertNotEqual(net['grade'], 'info')   # an info finding never sets the grade

    def test_frame_budget(self):
        e = engine.Engine(self.db, local_bssids=set())
        mgmt_frame = beacon(OTHER, 'Flood', 6, 'open')
        data_frame = radiotap(2437, -50) + struct.pack('<HH', 0x0008, 0) + b'\x00' * 22
        passed = [e.within_budget(data_frame, T0) for _ in range(engine.FRAME_BUDGET_SOFT)]
        self.assertTrue(all(passed))
        self.assertFalse(e.within_budget(data_frame, T0))       # over the soft limit: data dropped
        self.assertTrue(e.within_budget(mgmt_frame, T0))        # management still goes through
        for _ in range(engine.FRAME_BUDGET_HARD):
            e.within_budget(mgmt_frame, T0)
        self.assertFalse(e.within_budget(mgmt_frame, T0))       # over the hard limit: nothing
        self.assertTrue(e.within_budget(data_frame, T0 + 1))    # a new second, a new budget
        self.assertGreater(e.frames_over_budget, 0)
        self.assertFalse(e.within_budget(b'\x00', T0 + 1) and False)  # never raises on short frames
        e.conn.close()

    def test_healthy_flag(self):
        radio = engine.Radio('wlanXmon', [1], False, 0.1)
        e = engine.Engine(self.db, radios=[radio], local_bssids=set())
        e.running = True
        e.write_status()
        self.assertTrue(e.last_status['healthy'])
        radio.error = 'wlanXmon stopped working'
        e.write_status()
        self.assertFalse(e.last_status['healthy'])
        e.conn.close()

    def test_lost_radio_is_reopened(self):
        import socket
        import threading
        import time as _time

        class BrokenSocket(socket.socket):
            def recv(self, *args):
                raise OSError(100, 'Network is down')

        class FakeRadio(engine.Radio):
            broken = True
            opens = 0

            def open(self):
                FakeRadio.opens += 1
                a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                self._peer = b
                if FakeRadio.broken:
                    self.sock = BrokenSocket(a.family, a.type, fileno=a.detach())
                    b.send(b'x')                    # readable, so recv() is called and fails
                else:
                    a.setblocking(False)
                    self.sock = a

        radio = FakeRadio('wlanXmon', [1], False, 0.1)
        holder = {}

        def run():   # SQLite connections belong to the thread that opens them
            holder['engine'] = engine.Engine(self.db, radios=[radio], local_bssids=set())
            holder['engine'].run_live()
            holder['engine'].conn.close()

        old = engine.RADIO_RETRY
        engine.RADIO_RETRY = 0.3
        t = threading.Thread(target=run)
        t.start()
        try:
            while 'engine' not in holder:
                _time.sleep(0.01)
            e = holder['engine']
            deadline = _time.time() + 5
            while 'stopped working' not in (radio.error or '') and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertIn('stopped working', radio.error or '')
            self.assertFalse(e.running and not radio.error)   # not healthy while in error
            FakeRadio.broken = False                     # the adapter is back
            deadline = _time.time() + 5
            while radio.error and _time.time() < deadline:
                _time.sleep(0.05)
            self.assertIsNone(radio.error)
            self.assertGreaterEqual(FakeRadio.opens, 2)
            self.assertTrue(e.running)
        finally:
            if 'engine' in holder:
                holder['engine'].running = False
            t.join(5)
            engine.RADIO_RETRY = old

if __name__ == '__main__':
    unittest.main(verbosity=1)
