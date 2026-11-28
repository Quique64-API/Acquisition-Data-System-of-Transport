#!/usr/bin/env python3
"""Read-only decoder for original ESP32 A 32-byte COBS/CRC-16 binary frames.

Input is v0.3 run's wire.bin (if it stores the unmodified TCP byte stream).
Output is a SEPARATE derived folder; never overwrite original logs.
Supports the verified .ino's ID_ENV=0x1B0 and ID_ACCEL=0x120; no CAN.
"""
import argparse
import csv
import pathlib
import struct

ENV_FIELDS = ['sample_us','boot_id','stream_seq','frame_seq',
              'temp_c','humidity_pct','pressure_pa','pressure_hpa','valid']
ACC_FIELDS = ['sample_us','boot_id','stream_seq','frame_seq',
              'ax_g','ay_g','az_g','clipped_flags']


def crc16(raw):
    crc=0xFFFF
    for value in raw:
        crc ^= value << 8
        for _ in range(8):
            crc=((crc<<1)^0x1021) & 0xFFFF if crc&0x8000 else (crc<<1)&0xFFFF
    return crc


def cobs_decode(enc):
    data=bytearray(); offset=0
    while offset<len(enc):
        code=enc[offset]
        if code==0 or offset+code>len(enc)+1:
            raise ValueError('Bad COBS code')
        offset+=1
        chunk_end=offset+code-1
        if chunk_end>len(enc):raise ValueError('Truncated COBS frame')
        data.extend(enc[offset:chunk_end]);offset=chunk_end
        if code<255 and offset<len(enc):data.append(0)
    return bytes(data)


def decode_frame(framed):
    raw=cobs_decode(framed)
    if len(raw)!=30 or raw[0]!=1 or struct.unpack_from('<H',raw,28)[0]!=crc16(raw[:28]):
        return None
    kind=struct.unpack_from('<H',raw,2)[0]
    boot,frame,stream,sample=struct.unpack_from('<IIII',raw,4)
    if kind==0x1B0:
        tc,hum,pa=struct.unpack_from('<hHI',raw,20)
        valid=tc!=-32768 and pa!=0xFFFFFFFF
        return 'env',{'sample_us':sample,'boot_id':boot,'frame_seq':frame,'stream_seq':stream,
           'temp_c':tc/100 if valid else None,
           'humidity_pct': hum/100 if hum!=65535 and valid else None,
           'pressure_pa':pa if valid else None,
           'pressure_hpa':pa/100 if valid else None,'valid':valid}
    if kind==0x120:
        x,y,z,flags=struct.unpack_from('<hhhH',raw,20)
        return 'acc',{'sample_us':sample,'boot_id':boot,'frame_seq':frame,'stream_seq':stream,
                      'ax_g':x/1000,'ay_g':y/1000,'az_g':z/1000,'clipped_flags':flags}
    return None


def decode_file(source, out_dir, include_accel=True):
    source=pathlib.Path(source).resolve()
    if not source.is_file():raise FileNotFoundError(source)
    out_dir=pathlib.Path(out_dir).resolve();out_dir.mkdir(parents=True,exist_ok=True)
    # Do not write inside original run directory.
    if out_dir==source.parent or source.parent in out_dir.parents:
        raise ValueError('Derived output must be outside the source run directory')
    env=[];acc=[];bad=0;frames=0;buffer=bytearray()
    with source.open('rb') as f:
        while True:
            block=f.read(65536)
            if not block:break
            for b in block:
                if b:
                    if len(buffer)<512:buffer.append(b)
                    else:bad+=1;buffer.clear()
                else:
                    if not buffer:continue
                    frames+=1
                    try:decoded=decode_frame(bytes(buffer))
                    except ValueError:decoded=None
                    buffer.clear()
                    if decoded is None:bad+=1;continue
                    kind,row=decoded
                    if kind=='env':env.append(row)
                    elif include_accel and kind=='acc':acc.append(row)
    for name,rows,fields in [('bme280.csv',env,ENV_FIELDS),('acceleration.csv',acc,ACC_FIELDS)]:
        if name=='acceleration.csv' and not include_accel:continue
        path=out_dir/name
        with path.open('w',newline='',encoding='utf-8') as f:
            writer=csv.DictWriter(f,fieldnames=fields)
            writer.writeheader();writer.writerows(rows)
    return {'frames':frames,'rejected':bad,'env':len(env),'accel':len(acc),'output':str(out_dir)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('wire_bin',type=pathlib.Path,help='v0.3 existing run wire.bin')
    p.add_argument('--output',type=pathlib.Path,default=None)
    p.add_argument('--no-accel',action='store_true')
    args=p.parse_args()
    dest=args.output or pathlib.Path.home()/'daikin-v04_2'/'logs'/'node_a'/'decoded'/args.wire_bin.parent.name
    result=decode_file(args.wire_bin,dest,not args.no_accel)
    print(result)
    if not result['frames'] or (result['env']==0 and result['accel']==0):
        print('WARNING: No recognized frames; check whether wire.bin contains ESP32 A COBS stream')

if __name__=='__main__':main()
