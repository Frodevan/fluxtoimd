#!/usr/bin/env python3
# data extraction from floppy disk flux transition images
# Copyright 2016 Eric Smith <spacewar@gmail.com>

#    This program is free software: you can redistribute it and/or
#    modify it under the terms of version 3 of the GNU General Public
#    License as published by the Free Software Foundation.

#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
#    General Public License for more details.

#    You should have received a copy of the GNU General Public License
#    along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

import argparse
import regex as re
from collections import OrderedDict

from scp import SCP      # SuperCardPro image format
from dfi import DFI      # DiscFerret image format
from kfsf import KFSF    # KryoFlux stream format
from adpll import ADPLL
from crc import CRC
from modulation import *
from imagedisk import ImageDisk


#
# Manual debugging/analysis settings
#
tracks = []
log_full_raw_dump = False
log_full_dump = False
debug_dump = False


def hex_dump(b, prefix = ''):
    for i in range(0, len(b), 16):
        print(prefix + '%02x: ' % i, end='')
        for j in range(16):
            if (i + j) < len(b):
                print('%02x ' % b[i+j], end='')
            else:
                print('   ', end='')
        for j in range(16):
            if (i + j) < len(b):
                if 0x20 <= b[i+j] <= 0x7e:
                    print('%c' % b[i+j], end='')
                elif 0x20 <= (b[i+j]&0x7f) <= 0x7e:
                    print('%c' % (b[i+j]&0x7f), end='')
                else:
                    print('.', end='')
        print()


# Flux transitions close to each other read back further apart than they
# were written, at the expense of the longer intervals next to them. This
# moves each transition back toward its nearest neighbor, by a fraction of
# the difference between the intervals on either side of it.
def peak_shift_compensation(di, fraction):
    d = list(di)
    for i in range(len(d)):
        if 0 < i < len(d) - 1:
            yield d[i] + fraction * (2 * d[i] - d[i-1] - d[i+1])
        else:
            yield d[i]


def prep_track(modulation,
               image,
               track,
               side,
               peak_shift = 0.0):
    if track in modulation.tracks_00 and side == 0:
        current_hbc = hbc_00
    else:
        current_hbc = hbc

    block = image.blocks[(track, side, 1)]

    di = block.get_delta_iter()

    if peak_shift != 0.0:
        di = peak_shift_compensation(di, peak_shift)

    adpll = ADPLL(di,
                  osc_period = current_hbc,
                  max_adj_pct = 3.0,
                  window_pct = 50.0,
                  freq_adj_factor = 0.005,
                  phase_adj_factor = 0.1)

    bits = ''
    for b in adpll:
        bits += '01'[b]

    if log_full_raw_dump:
        print(len(bits))
        print(bits)

    if log_full_dump:
        for i in range(modulation.byte_length):
            print(i)
            hex_dump(modulation.decode(bits[i:]))
        if hasattr(modulation, 'data_byte_length') and hasattr(modulation, 'decode_data_field'):
            for i in range(modulation.data_byte_length):
                print(i)
                hex_dump(modulation.decode_data_field(bits[i:]))

    return bits


def dump_track(modulation,
               image,
               track,
               side,  # 0 or 1
               require_index_mark = False,
               verbose = False,
               retry_peak_shift = False):

    sectors = OrderedDict()

    if track in modulation.tracks_00 and side == 0:
        expected = sectors_per_track_00
    else:
        expected = sectors_per_track

    # A track with bad or missing sectors may be suffering from peak shift.
    # Try again with compensation, and keep the sectors that now have a good
    # CRC. Sectors that were already good are left as they were read.
    for peak_shift in [0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3]:
        if peak_shift != 0.0:
            print('retrying track %d side %d with peak shift compensation %g' % (track, side, peak_shift))

        bits = prep_track(modulation, image, track, side, peak_shift)
        if 'ZilogMCZ' in str(modulation):
            track_data = dump_track_hard_zilog(modulation, bits, track, verbose)
        elif 'TektronixTEKDOS' in str(modulation):
            track_data = dump_track_hard_tekdos(modulation, bits, track, verbose)
        else:
            track_data = dump_track_soft(modulation, bits, track, side, require_index_mark, verbose)

        for s in track_data:
            if s not in sectors or (sectors[s][2] and (not track_data[s][2] or sectors[s][1] is None)):
                sectors[s] = track_data[s]

        good = len([s for s in sectors if not sectors[s][2]])
        if not retry_peak_shift or good >= expected:
            break

    return sectors


def dump_track_hard_tekdos(modulation, bits, track, verbose = False):
    current_crc = crc
    sectors = OrderedDict()

    preamble_mark_locs = [m.start() for m in re.finditer(modulation.preamble_mark, bits, overlapped = True)]

    for preamble_mark in preamble_mark_locs:
        block = modulation.decode(bits[preamble_mark:preamble_mark + len(modulation.preamble_mark) - modulation.preamble_overshoot + modulation.byte_length * (3 + modulation.default_bytes_per_sector + 2)])
        sector = block[modulation.preamble_length:modulation.preamble_length + 3 + modulation.default_bytes_per_sector + 2]

        if len(sector) < 3 + modulation.default_bytes_per_sector + 2:
            break

        current_crc.reset()
        current_crc.comp(sector[1:])  # Address mark not included in CRC here

        sector_nr = sector[2]
        track_nr = sector[1]

        if track_nr != track or not (modulation.default_first_sector <= sector_nr < modulation.default_first_sector + modulation.default_sectors_per_track):
            if verbose:
                print("*** bad sector id track %d: sector nr %d track nr %d" % (track, sector_nr, track_nr))
                hex_dump(block)
            continue

        if (sector_nr in sectors) and (sectors[sector_nr][1] is not None) and not sectors[sector_nr][2]:
            if current_crc.get() == 0:
                if verbose:
                    print("*** good data CRC track %d sector %d" % (track, sector_nr))
                for i in range(modulation.default_bytes_per_sector):
                    if sectors[sector_nr][1][i] != sector[i+3]:
                        print("*** Two mismatching good sectors track %d sector %d" % (track, sector_nr))
                        sectors[sector_nr][2] = True
                        break
            elif verbose:
                print("*** redundant bad data CRC track %d sector %d" % (track, sector_nr))
            continue  # already have this one and it was a good read


        if current_crc.get() == 0:
            if verbose:
                print("*** good data CRC track %d sector %d" % (track, sector_nr))
            sectors[sector_nr] = [False, sector[3:3+modulation.default_bytes_per_sector], False]
        else:
            if verbose:
                print("*** bad data CRC track %d sector %d" % (track, sector_nr))
                hex_dump(sector)
            sectors[sector_nr] = [False, sector[3:3+modulation.default_bytes_per_sector], True]
    return sectors


def dump_track_hard_zilog(modulation, bits, track, verbose = False):
    current_crc = crc
    sectors = OrderedDict()

    preamble_mark_locs = [m.start() for m in re.finditer(modulation.preamble_mark, bits, overlapped = True)]

    for preamble_mark in preamble_mark_locs:
        block = modulation.decode(bits[preamble_mark:preamble_mark + len(modulation.preamble_mark) - modulation.preamble_overshoot + modulation.byte_length * modulation.default_bytes_per_sector])
        sector = block[modulation.preamble_length:modulation.preamble_length + modulation.default_bytes_per_sector]

        current_crc.reset()
        current_crc.comp(sector)

        sector_nr = sector[0]&0x7f
        track_nr = sector[1]

        if track_nr != track or not (modulation.default_first_sector <= sector_nr < modulation.default_first_sector + modulation.default_sectors_per_track):
            if verbose:
                print("*** bad sector id track %d: sector nr %d track nr %d" % (track, sector_nr, track_nr))
                hex_dump(block)
            continue

        if (sector_nr in sectors) and (sectors[sector_nr][1] is not None) and not sectors[sector_nr][2]:
            if current_crc.get() == 0:
                if verbose:
                    print("*** good data CRC track %d sector %d" % (track, sector_nr))
                for i in range(modulation.default_bytes_per_sector):
                    if sectors[sector_nr][1][i] != sector[i]:
                        print("*** Two mismatching good sectors track %d sector %d" % (track, sector_nr))
                        sectors[sector_nr][2] = True
                        break
            elif verbose:
                print("*** redundant bad data CRC track %d sector %d" % (track, sector_nr))
            continue  # already have this one and it was a good read


        if current_crc.get() == 0:
            if verbose:
                print("*** good data CRC track %d sector %d" % (track, sector_nr))
            sectors[sector_nr] = [False, sector, False]
        else:
            if verbose:
                print("*** bad data CRC track %d sector %d" % (track, sector_nr))
                hex_dump(sector)
            sectors[sector_nr] = [False, sector, True]
    return sectors


def dump_track_soft(modulation,
                    bits,
                    track,
                    side,  # 0 or 1
                    require_index_mark = False,
                    verbose = False):

    if track in modulation.tracks_00 and side == 0:
        current_crc = crc_00
    else:
        current_crc = crc

    sectors = OrderedDict()

    if require_index_mark and index_address_mark in modulation:
        index_address_mark_locs = [m.start() for m in re.finditer(modulation.index_address_mark, bits)]
        if not index_address_mark_locs:
            print('track %d: no index address mark found' % track)
            return sectors

    id_address_mark_locs = [m.start() for m in re.finditer(modulation.id_address_mark, bits)]
    if debug_dump:
        print('id address marks at: ', id_address_mark_locs)

    for id_pos in id_address_mark_locs:
        if debug_dump:
            print('id address mark at channel bit %d' % id_pos)
        id_field = modulation.decode(bits[id_pos: id_pos + len(modulation.id_address_mark) + modulation.byte_length * (modulation.id_field_length + 2)])
        current_crc.reset()
        if (modulation.crc_includes_address_mark):
            current_crc.comp(id_field)
        else:
            current_crc.comp(id_field[modulation.address_mark_length:])
        if current_crc.get() != 0:
            print("*** bad ID field CRC %04x" % current_crc.get())
            hex_dump(id_field)
            continue
        if modulation.id_field_length == 2:
            # HP M2FM ID field only contains two bytes for track and sector
            id_track, id_sector = id_field[1:3]
            if id_sector < 0x80:
                id_head = 0
            else:
                id_sector -= 0x80
                id_head = 1
            id_size = 1
        elif modulation.id_field_length == 4:
            id_track, id_head, id_sector, id_size = id_field[modulation.address_mark_length:modulation.address_mark_length+4]
        else:
            print("*** ID field with unknown format")
            hex_dump(id_field)
            continue
        print('head %d track %02d sector %02d' % (id_head, id_track, id_sector))
        if id_head != side:
            print("*** ID field with wrong head number")
            hex_dump(id_field)
            continue
        if id_track != track:
            print("*** ID field with wrong track number")
            hex_dump(id_field)
            continue

        bc = 128 << id_size
        if bc not in modulation.expected_sector_sizes:
            print("*** ID field with unexpected sector size")
            hex_dump(id_field)
        if (id_sector in sectors) and (sectors[id_sector][1] is not None) and not sectors[id_sector][2]:
            continue  # already have this one and it was a good read
        # Mark sector bad to start with
        sectors[id_sector] = [False, None, True]

        deleted = False
        found = False

        expected_gap2 = modulation.id_to_data_half_bits
        gap2_tolerance = 50
        if hasattr(modulation, 'id_field_length_factor'):
            # ID field and address marks take up more channel bits than usual
            expected_gap2 = modulation.id_to_data_half_bits * modulation.id_field_length_factor
            gap2_tolerance = 50 * modulation.id_field_length_factor

        data_pos = id_pos + len(modulation.id_address_mark) + modulation.byte_length * (modulation.id_field_length + 2) - 1
        while not found and data_pos - id_pos <= (expected_gap2 + gap2_tolerance):
            data_pos = bits.find(modulation.data_address_mark, data_pos+1)
            if data_pos - id_pos < 0:
                if debug_dump:
                    print('no data mark found past {}!'.format(data_pos))
                break
            if debug_dump:
                print('checking data mark at offset {}'.format(data_pos - id_pos))
            if (expected_gap2 - gap2_tolerance) <= (data_pos - id_pos) <= (expected_gap2 + gap2_tolerance):
                if debug_dump:
                    print('  data address mark at channel bit offset %d' % (data_pos - id_pos))
                found = True

        if not found and hasattr(modulation, 'deleted_data_address_mark'):
            data_pos = id_pos + len(modulation.id_address_mark) + modulation.byte_length * (modulation.id_field_length + 2) - 1
            while not found and data_pos - id_pos <= (expected_gap2 + gap2_tolerance):
                data_pos = bits.find(modulation.deleted_data_address_mark, data_pos + 1)
                if data_pos - id_pos < 0:
                    if debug_dump:
                        print('no deleted data mark found past {}!'.format(data_pos))
                    break
                if debug_dump:
                    print('checking deleted data mark at offset {}'.format(data_pos - id_pos))
                if (expected_gap2 - gap2_tolerance) <= (data_pos - id_pos) <= (expected_gap2 + gap2_tolerance):
                    print('  deleted data address mark at channel bit offset %d' % (data_pos - id_pos))
                    found = True
                    deleted = True

        if not found:
            print('*** ID field without data field ***')
            hex_dump(id_field)
            continue

        if 'DECRX02' in str(modulation):
            # DEC RX02 data field is not encoded like the ID field, and is 256
            # bytes even though the ID field says 128. Needs the bit following
            # the CRC as well to decode
            bc = modulation.default_bytes_per_sector
            data_field = modulation.decode_data_field(bits[data_pos: data_pos + len(modulation.data_address_mark) + (bc + 2) * modulation.data_byte_length + 2])
        else:
            data_field = modulation.decode(bits[data_pos: data_pos + len(modulation.data_address_mark) + (bc + 2) * modulation.byte_length])
        current_crc.reset()
        if (modulation.crc_includes_address_mark):
            current_crc.comp(data_field)
        else:
            current_crc.comp(data_field[modulation.address_mark_length:])
        if current_crc.get() == 0:
            sectors[id_sector] = [deleted, data_field[modulation.address_mark_length:bc+modulation.address_mark_length], False]
        else:
            print("*** bad data field CRC track %d side %d sector %d" % (track, side, id_sector))
            if verbose:
                hex_dump(data_field)
            # Only update sector if bad to prevent overwriting good with bad
            if sectors[id_sector][2]:
                sectors[id_sector] = [deleted, data_field[modulation.address_mark_length:bc+modulation.address_mark_length], True]

    return sectors


parser = argparse.ArgumentParser(description = 'DFI library test, prints flux transition time histogram for a chosen track',
                                     formatter_class = argparse.ArgumentDefaultsHelpFormatter)
parser.add_argument('flux_image', type=argparse.FileType('rb'))
parser.add_argument('imagedisk_image', type=argparse.FileType('wb'))
parser.add_argument('-C', '--comment', action = 'store')

parser.add_argument('-F', '--flux_format', choices=['dfi', 'ksf', 'scp'], default = 'dfi')

parser_modulation = parser.add_mutually_exclusive_group(required = False)
parser_modulation.add_argument('--fm',   action = 'store_const', const = FM,   dest = 'modulation', help = 'FM modulation, IBM 3740 single density')
parser_modulation.add_argument('--mfm',  action = 'store_const', const = MFM,  dest = 'modulation', help = 'MFM modulation, IBM System/34 double density')
parser_modulation.add_argument('--intelm2fm', action = 'store_const', const = IntelM2FM, dest = 'modulation', help = 'M2FM modulation, Intel MDS, SBC 202 double density')
parser_modulation.add_argument('--hpm2fm', action = 'store_const', const = HPM2FM, dest = 'modulation', help = 'M2FM modulation, HP 7902/9885/9895 double density')
parser_modulation.add_argument('--rx02', action = 'store_const', const = DECRX02, dest = 'modulation', help = 'FM/modified MFM modulation, DEC RX02 double density')
parser_modulation.add_argument('--tandbergmfm',  action = 'store_const', const = TandbergMFM,  dest = 'modulation', help = 'MFM modulation, Tandberg double density')
parser_modulation.add_argument('--altosmfm', action = 'store_const', const = AltosMFM, dest = 'modulation', help = 'MFM modulation, Altos CP/M double density')
parser_modulation.add_argument('--gcr',  action = 'store_const', const = MetropolisGCR,  dest = 'modulation', help = 'GCR modulation, Metropolis FDC')
parser_modulation.add_argument('--zilog',  action = 'store_const', const = ZilogMCZ,  dest = 'modulation', help = 'FM modulation, hard-sectored, Zilog MCZ-1')
parser_modulation.add_argument('--tek',  action = 'store_const', const = TektronixTEKDOS,  dest = 'modulation', help = 'FM modulation, hard-sectored, Tektronix TEKDOS')

parser.set_defaults(modulation = FM)

parser.add_argument('-s', '--sides',      type=int, default = 1, choices = [1, 2], help='number of sides')
parser.add_argument('-t', '--tracks',     type=int, default = 77, help='number of tracks')
parser.add_argument('-n', '--sectors',     type=int, default = -1, help='number of sectors')

parser.add_argument('-f', '--frequency',  type=float, help = 'sample rate in MHz', default=25.0)
parser.add_argument('-b', '--bit-rate',   type=float, help = 'bit rate in Kbps')
parser.add_argument('-fs', '--firstsector', type=int, default = -1, help='first sector in cylinder')
parser.add_argument('--index',            action = 'store_true', help = 'require tracks to have index address marks')
parser.add_argument('--peak-shift',       action = 'store_true', help = 'retry tracks with bad or missing sectors using peak shift compensation')
parser.add_argument('-v', '--verbose',    action = 'store_true')
args = parser.parse_args()

if args.flux_format == 'dfi':
    flux_image = DFI(args.flux_image, frequency = args.frequency * 1.0e6)
elif args.flux_format == 'ksf':
    flux_image = KFSF(args.flux_image)
elif args.flux_format == 'scp':
    flux_image = SCP(args.flux_image)

if args.modulation == HPM2FM and args.index:
    print("index mark option ignored, as HP M2FM doesn't use index marks")
    args.index = False

if args.imagedisk_image is not None:
    if args.comment is not None:
        imd = ImageDisk(comment=args.comment)
    else:
        imd = ImageDisk()

if args.bit_rate is None:
    args.bit_rate = args.modulation.default_bit_rate_kbps

crc = CRC(args.modulation.crc_params)
crc.make_table(8)
bit_rate = args.bit_rate
hbr = bit_rate * 2000   # half-bit rate in Hz
hbc = 1/hbr                  # half-bit cycle in s
first_sector = args.firstsector
if first_sector == -1:
    first_sector = args.modulation.default_first_sector
sectors_per_track = args.modulation.default_sectors_per_track

if args.sectors > 0:
    sectors_per_track = args.sectors

bad_sectors = 0
data_sectors = 0
deleted_sectors = 0
total_sectors = 0

modulation_00 = args.modulation
bit_rate_00 = bit_rate
if hasattr(modulation_00, 'modulation_00'):
    modulation_00 = args.modulation.modulation_00
    bit_rate_00 = modulation_00.default_bit_rate_kbps

crc_00 = CRC(modulation_00.crc_params)
crc_00.make_table(8)
hbr_00 = bit_rate_00 * 2000   # half-bit rate in Hz
hbc_00 = 1/hbr_00             # half-bit cycle in s
first_sector_00 = modulation_00.default_first_sector
if first_sector > first_sector_00:
    first_sector_00 = first_sector
sectors_per_track_00 = modulation_00.default_sectors_per_track
if sectors_per_track < sectors_per_track_00:
    sectors_per_track_00 = sectors_per_track

if len(tracks) == 0:
    tracks = range(args.tracks)
image_bin = bytes()
for track_num in tracks:
    for side_num in range(args.sides):
        try:
            if track_num in args.modulation.tracks_00 and side_num == 0:
                track = dump_track(modulation_00, flux_image, track_num, side_num, require_index_mark = args.index, verbose = args.verbose, retry_peak_shift = args.peak_shift)
            else:
                track = dump_track(args.modulation, flux_image, track_num, side_num, require_index_mark = args.index, verbose = args.verbose, retry_peak_shift = args.peak_shift)
        except Exception as e:
            if debug_dump:
                raise e
            print('*** BAD no-data: Track %02d side %01d failed to dump due to error' % (track_num, side_num))
            print(e)
            bad_sectors += sectors_per_track
            total_sectors += sectors_per_track
            continue
        if args.verbose:
            print('track %2d' % track_num, end='')
            if args.sides > 1:
                print(' side %d' % side_num, end='')
            print(': ', end='')

        if track_num in args.modulation.tracks_00 and side_num == 0:
            sector_range = range(first_sector_00, first_sector_00 + sectors_per_track_00)
        else:
            sector_range = range(first_sector, first_sector + sectors_per_track)
        for sector_num in sector_range:
            total_sectors += 1
            # If sector not found or bad data (CRC error)
            if sector_num not in track or track[sector_num][2]:
                if args.verbose:
                    print('*', end='')
                bad_sectors += 1
                continue
            sector = track[sector_num]
            if sector[0]:
                if args.verbose:
                    print('D', end='')
                deleted_sectors += 1
            else:
                if args.verbose:
                    print('.', end='')
                data_sectors += 1
        if args.verbose:
            print()

        if args.imagedisk_image is not None:
            for sector_num in sector_range:
                if sector_num not in track:
                    print('*** BAD nodata: head %01d track %02d sector %02d' % (side_num, track_num, sector_num))
                elif track[sector_num][1] is not None:
                    image_bin += bytes(track[sector_num][1])
            for sector_num in track:
                deleted = track[sector_num][0]
                data = track[sector_num][1]
                bad = track[sector_num][2]
                if data is not None:
                    #print('writing track %02d sector %02d\n' % (track_num, sector_num))
                    if bad:
                        print('*** BAD: head %01d track %02d sector %02d' % (side_num, track_num, sector_num))
                    try:
                        if track_num in args.modulation.tracks_00 and side_num == 0:
                            imd.write_sector(modulation_00.imagedisk_mode,
                                             track_num,  # cylinder
                                             side_num,   # head
                                             sector_num,
                                             bytes(data),
                                             deleted = deleted,
                                             bad = bad)
                        else:
                            imd.write_sector(args.modulation.imagedisk_mode,
                                             track_num,  # cylinder
                                             side_num,   # head
                                             sector_num,
                                             bytes(data),
                                             deleted = deleted,
                                             bad = bad)
                    except ImageDisk.InvalidSectorSizeException as e:
                        print('*** ERROR: %s. Could not write, skipping' % e)
                else:
                    # If sector not found then no data written to file for sector
                    print('*** BAD nodata: head %01d track %02d sector %02d' % (side_num, track_num, sector_num))
                    pass

if args.imagedisk_image is not None:
    if args.imagedisk_image.name[-4:].lower() == '.imd':
        imd.write(args.imagedisk_image)
    else:
        args.imagedisk_image.write(image_bin)

print('\n%d data sectors, %d deleted data sectors, %d bad sectors, out of %d' % (data_sectors, deleted_sectors, bad_sectors, total_sectors))

