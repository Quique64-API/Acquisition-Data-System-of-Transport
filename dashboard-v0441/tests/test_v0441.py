"""Isolated synthetic checks. Live camera/hotspot behavior is not simulated."""
import ast
import csv
import json
import struct
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pi4'))
from tail_cache_v0441 import CsvTail,WireEnvTail,LiveCache
from decode_esp32_a_wire import crc16
from strain_model import BeamModel,mode_shape_and_curvature,estimate_microstrain
from session_export_v0441 import Settings,archive_for,VideoClip,sequence_metrics,export_session


def test_csv_tailer_reuses_offset_and_does_not_reparse_header(tmp_path):
    p=tmp_path/'acceleration.csv'
    p.write_bytes(b'recv_utc,ax_g,ay_g,az_g\n2026-11-19T10:00:00Z,1,2,3\n')
    r=CsvTail(limit=4)
    assert r.poll(p)==1
    assert len(r.recent())==1
    assert r.poll(p)==0
    assert r.recent()[0][1]['ax_g']=='1'
    with p.open('ab') as f:f.write(b'2026-11-19T10:00:01Z,4,5')
    assert r.poll(p)==0 # partial line retained
    with p.open('ab') as f:f.write(b',6\n')
    assert r.poll(p)==1
    assert len(r.since(1))==1
    assert r.since(1)[0][1]['az_g']=='6'


def test_csv_tailer_bounded_and_truncation(tmp_path):
    p=tmp_path/'pitot.csv'
    p.write_text('seq,airspeed_kmh\n'+''.join(f'{n},{n*2}\n' for n in range(30)))
    r=CsvTail(limit=5,initial_bytes=90)
    assert r.poll(p)>0
    assert len(r.recent())==5
    assert int(r.recent()[-1][1]['seq'])==29
    p.write_text('seq,airspeed_kmh\n1,2\n')
    assert r.poll(p)==1
    assert len(r.recent())==1
    assert r.recent()[0][1]['seq']=='1'


def cobs_encode(raw):
    out=bytearray(b'\x00');code=1;start=0
    for b in raw:
        if b==0:
            out[start]=code;start=len(out);out.append(0);code=1
        else:
            out.append(b);code+=1
            if code==255:
                out[start]=code;start=len(out);out.append(0);code=1
    out[start]=code
    return bytes(out)+b'\x00'


def frame_env(temp=2533,rh=3700,pressure=80850,seq=21):
    raw=bytearray(30)
    raw[0]=1
    struct.pack_into('<H',raw,2,0x1b0)
    struct.pack_into('<IIII',raw,4,13,123,seq,4_120_000)
    struct.pack_into('<hHI',raw,20,temp,rh,pressure)
    struct.pack_into('<H',raw,28,crc16(raw[:28]))
    return cobs_encode(raw)


def test_wire_env_tailer_decodes_active_partial_frame(tmp_path):
    p=tmp_path/'wire.bin'
    payload=frame_env()
    p.write_bytes(payload[:15])
    tail=WireEnvTail()
    assert tail.poll(p)==0
    with p.open('ab') as f:f.write(payload[15:])
    assert tail.poll(p)==1
    data=tail.recent()
    assert len(data)==1
    assert data[0]['temp_c']==pytest.approx(25.33)
    assert data[0]['humidity_pct']==37
    assert data[0]['pressure_pa']==80850
    assert tail.poll(p)==0


def test_live_cache_independence(tmp_path):
    runs=tmp_path/'runs';run=runs/'real_tcp_20261119T010000Z';run.mkdir(parents=True)
    (run/'acceleration.csv').write_text('recv_utc,esp_us,ax_g,ay_g,az_g\n2026-11-19T01:00:00Z,10000,0,0,-1\n')
    (run/'wire.bin').write_bytes(frame_env())
    gps=tmp_path/'gps.csv';gps.write_text('received_utc,fix_valid,latitude,longitude,speed_kmph\n2026-11-19T01:00:00Z,True,22.5,-101.0,20\n')
    pit=tmp_path/'pit.csv';pit.write_text('received_utc,seq,airspeed_kmh\n2026-11-19T01:00:00Z,1,18\n')
    c=LiveCache(runs,gps,pit);c.poll()
    snap=c.snapshot()
    assert snap['run']==run.name
    assert len(snap['accel'])==len(snap['gps'])==len(snap['pitot'])==1
    assert len(snap['env'])==1
    name,added=c.new_acceleration(None,'',n=100)
    assert name==run.name and len(added)==1
    assert c.new_acceleration(added[-1][0],name)[1]==[]


def test_fixed_fixed_model_clamped_ends():
    m=BeamModel('fixed_fixed',0.33,0.020,0.18,0.165,24.0)
    for x in [0,0.33]:
        phi,_=mode_shape_and_curvature(x,m)
        assert abs(phi)<1e-8
    fs=100;t=np.arange(1000)/fs
    y=0.02*np.sin(2*np.pi*24*t)
    estimate=estimate_microstrain(y,fs,m)
    assert np.all(np.isfinite(estimate))
    assert np.max(np.abs(estimate))>0


def test_export_preserves_all_original_columns(tmp_path):
    s=Settings(tmp_path/'runs',tmp_path/'stage',tmp_path/'exports')
    rid='real_tcp_20261119T005907Z';r=s.runs_dir/rid;r.mkdir(parents=True)
    ts=pd.date_range('2026-11-19T00:59:08Z',periods=501,freq='100ms')
    pd.DataFrame({'recv_utc':ts.astype(str),'ax_g':np.zeros(501)}).to_csv(r/'acceleration.csv',index=False)
    for name in ('acceleration_frequency.csv','status.csv','packets.jsonl'):(r/name).write_text('existing record')
    (r/'wire.bin').write_bytes(b'real wire preserved')
    (r/'summary.json').write_text(json.dumps({'status':'CHECK'}))
    bme=s.staging_dir/'logs/node_a/decoded'/rid;bme.mkdir(parents=True)
    pd.DataFrame({'temp_c':[25],'humidity_pct':[40],'pressure_pa':[80850]}).to_csv(bme/'bme280.csv',index=False)
    gp=s.staging_dir/'logs/node_a';pt=s.staging_dir/'logs/node_b';gp.mkdir(parents=True,exist_ok=True);pt.mkdir(parents=True,exist_ok=True)
    pd.DataFrame({'received_utc':ts[::10].astype(str),'fix_valid':[True]*51,
                  'latitude':[22.0]*51,'longitude':[-101.0]*51,'speed_kmph':[20.0]*51}).to_csv(gp/'gps.csv',index=False)
    pd.DataFrame({'received_utc':ts[::2].astype(str),'seq':np.arange(251),
                  'uptime_ms':np.arange(251)*200,'dp_pa':[3.3]*251,
                  'airspeed_kmh':[8]*251}).to_csv(pt/'pitot.csv',index=False)
    from datetime import datetime,timezone,timedelta
    first=ts[0].to_pydatetime()
    clip=VideoClip('test.mp4','/remote/test.mp4',first+timedelta(seconds=1),50.0,1234)
    def fetch(_s,_c,d):d.write_bytes(b'X'*1234)
    result=export_session(s,rid,clips_override=[clip],video_fetcher=fetch)
    import zipfile
    with zipfile.ZipFile(result) as z:
        assert z.testzip() is None
        assert len(z.namelist())==11
        assert b'dp_pa' in z.read(f'{rid}/sensors/pitot.csv')
        assert b'pressure_pa' in z.read(f'{rid}/sensors/bme280.csv')
        assert b'speed_kmph' in z.read(f'{rid}/sensors/gps.csv')
        assert b'camera.mp4' in z.namelist()[-2].encode() or any('camera.mp4' in n for n in z.namelist())
        m=json.loads(z.read(f'{rid}/manifest.json'))
        assert m['schema']=='DAIKIN_unified_session_v0.4.4.1'
        assert m['legacy_summary_status']=='CHECK'


def test_dashboard_structure_no_iframe_recorder_and_online_map():
    s=(Path(__file__).parents[1]/'pi4/dashboard_v0441.py').read_text()
    ast.parse(s)
    assert 'Scattermap(' in s and "style='open-street-map'" in s
    assert 'env-pressure' not in s and 'pitot-dp-plot' not in s
    assert 'html.Iframe(src=ARGS.pi4_dashboard_url' not in s
    assert 'extendData' in s
    assert 'Output(\'accel-plot\',\'extendData\')' in s


def test_maplibre_figure_generates_with_valid_fix():
    import plotly.graph_objects as go
    import math
    src=(Path(__file__).parents[1]/'pi4/dashboard_v0441.py').read_text()
    tree=ast.parse(src)
    funcs={n.name:n for n in tree.body if isinstance(n,ast.FunctionDef)}
    namespace={'go':go,'math':math}
    for name in ('num','gps_valid','onmap'):
        mod=ast.Module(body=[funcs[name]],type_ignores=[])
        exec(compile(mod,'<dashboard_functions>','exec'),namespace)
    rows=[(1,{'latitude':'22.15','longitude':'-100.99','fix_valid':'True'}),
          (2,{'latitude':'22.16','longitude':'-100.98','fix_valid':'True'})]
    assert all(namespace['gps_valid'](row) for _,row in rows)
    assert not namespace['gps_valid']({'latitude':'22.15','longitude':'-100.99','fix_valid':'False'})
    fig=namespace['onmap'](rows)
    assert fig.data[0].type=='scattermap'
    assert fig.layout.map.style=='open-street-map'
    assert float(fig.layout.map.center.lat)==pytest.approx(22.16)


def test_psd_survives_true_zero_values_and_finds_24hz():
    from psd_v0441 import psd_from_rows
    fs=100.;n=4096
    t=np.arange(n)/fs
    amp=0.16*np.sin(2*np.pi*24*t)
    rows=[{'esp_us':str(10_000*i+2000000),
           'ax_g':str(amp[i]),'ay_g':'0.0','az_g':'1.0',
           'boot_id':'42'} for i in range(n)]
    fig,estimated,reason,info=psd_from_rows(rows,'all')
    assert reason=='OK'
    assert estimated==pytest.approx(100,rel=0.001)
    assert len(fig.data)==4
    assert info['peaks_hz']['x']==pytest.approx(24,abs=0.1)
    assert info['continuous_samples']==n


def test_psd_flags_large_sample_discontinuities():
    from psd_v0441 import psd_from_rows
    rows=[]
    for i in range(500):
        rows.append({'esp_us':str(i*10_000 + (1000000 if i>=250 else 0)),
                     'ax_g':'0.0','ay_g':'0.0','az_g':'1.0',
                     'boot_id':'9'})
    fig,fs,reason,info=psd_from_rows(rows,'x',min_samples=256)
    assert fs==pytest.approx(100)
    assert 'Longest continuous interval' in reason
    assert len(fig.data)==0


def test_export_timestamp_tolerates_single_invalid_row(tmp_path):
    from session_export_v0441 import session_time_details
    run=tmp_path/'real_tcp_20261119T005907Z'
    run.mkdir()
    start=pd.Timestamp('2026-11-19T00:59:08Z')
    values=[(start+pd.Timedelta(milliseconds=10*i)).isoformat() for i in range(800)]
    values[52]='NOT_A_TIMESTAMP'
    values[55]='2099-11-01T00:00:00Z'
    pd.DataFrame({'recv_utc':values}).to_csv(run/'acceleration.csv',index=False)
    (run/'summary.json').write_text(json.dumps({'active_duration_s':8.0}))
    a,b,count,bad=session_time_details(run)
    assert count==800
    assert bad==2
    assert (b-a).total_seconds()==pytest.approx(7.99,abs=0.02)


def test_export_timestamp_rejects_broadly_corrupted_data(tmp_path):
    from session_export_v0441 import session_time_details
    run=tmp_path/'real_tcp_20261119T005907Z';run.mkdir()
    pd.DataFrame({'recv_utc':['bad']*100}).to_csv(run/'acceleration.csv',index=False)
    with pytest.raises(ValueError,match='0/100 valid'):
        session_time_details(run)


def test_legacy_recorder_button_uses_reachable_dynamic_redirect():
    s=(Path(__file__).parents[1]/'pi4/dashboard_v0441.py').read_text()
    assert "href='/v0441/recorder'" in s
    assert 'recorder_is_listening' in s
    assert '/v0441/recorder-health' in s
    assert 'psd_from_rows' in s
    assert 'no_update' in s
    # Prevent relapsing into the exact zero-to-NaN bug.
    assert 'or np.nan' not in s
