#!/usr/bin/env python3
"""DAIKIN v0.4.4.1 road-test optimization candidate, port 8055.

Live file tailing and data capture are independent of browser rendering.
Online GPS map is MapLibre/OSM and needs internet tile access.
This app never alters the locked v0.3 recorder or ESP32 firmware.
"""
from __future__ import annotations
import argparse
import json
import logging
import math
import os
import time
from datetime import datetime, timezone
import socket
from urllib.parse import urlsplit
from flask import request, redirect, Response
from pathlib import Path

import numpy as np
import plotly.graph_objects as go
from psd_v0441 import psd_from_rows
from dash import Dash, Input, Output, State, dcc, html, no_update
from flask import abort, jsonify, send_from_directory

from tail_cache_v0441 import LiveCache,DEFAULT_RUNS,DEFAULT_GPS,DEFAULT_PITOT
from export_watch_v0441 import ExportWatch
from session_export_v0441 import Settings,archive_for,RUN_ID_RE

PARSER=argparse.ArgumentParser(description=__doc__)
PARSER.add_argument('--host',default='0.0.0.0')
PARSER.add_argument('--port',type=int,default=8055)
PARSER.add_argument('--runs-dir',default=str(DEFAULT_RUNS))
PARSER.add_argument('--gps-csv',default=str(DEFAULT_GPS))
PARSER.add_argument('--pitot-csv',default=str(DEFAULT_PITOT))
PARSER.add_argument('--pi4-dashboard-url',default=os.environ.get('DAIKIN_V03_URL','http://172.20.10.2:8050'))
PARSER.add_argument('--pi5-video-url',default=os.environ.get('DAIKIN_CAMERA_URL','http://172.20.10.6:8888/daikin_cam'))
ARGS=PARSER.parse_args()
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
LOG=logging.getLogger('daikin.v0441')
CACHE=LiveCache(ARGS.runs_dir,ARGS.gps_csv,ARGS.pitot_csv)
WATCH=ExportWatch(Settings.defaults())
app=Dash(__name__,title='DAIKIN v0.4.4.1 � Optimized telemetry')

@app.server.get('/v0441/healthz')
def healthz():
    snap=CACHE.snapshot(accel=1,gps=1,pitot=1,env=True)
    return jsonify({'version':'0.4.4','run':snap['run'],
        'last_accel_utc':snap['accel'][-1][1].get('recv_utc') if snap['accel'] else None,
        'last_gps_utc':snap['gps'][-1][1].get('received_utc') if snap['gps'] else None,
        'last_pitot_utc':snap['pitot'][-1][1].get('received_utc') if snap['pitot'] else None,
        'bme_in_memory':len(snap['env']),'tail_errors':snap['errors']})


def recorder_is_listening():
    """Local port probe only. Never modifies the locked recorder process."""
    try:
        with socket.create_connection(('127.0.0.1',8050),timeout=0.20):
            return True
    except OSError:
        return False


@app.server.get('/v0441/recorder')
def recorder_redirect():
    """Use the current LAN host, not a stale hard-coded hotspot IP."""
    if recorder_is_listening():
        host=urlsplit(request.host_url).hostname or '127.0.0.1'
        if ':' in host and not host.startswith('['):host=f'[{host}]'
        return redirect(f'http://{host}:8050/',code=302)
    return Response("""<!doctype html><html><head><meta charset="utf-8"><title>DAIKIN recorder offline</title></head>
    <body style="font:16px system-ui;max-width:760px;margin:50px auto">
    <h2>Recording controls are offline</h2>
    <p>The original v0.3 recorder is not listening on Pi 4 TCP port 8050.
    The v0.4.4.1 dashboard remains functional, but it cannot start recordings by itself.</p>
    <p>Run this on Pi 4 SSH, then reload this page:</p>
    <pre style="padding:16px;background:#eee">bash ~/daikin-v04_4_1/ensure_recorder_v03.sh</pre>
    <p>No ESP32 firmware, previous recordings or v0.3 source files are modified.</p></body></html>""",status=503,mimetype='text/html')


@app.server.get('/v0441/recorder-health')
def recorder_health():
    return jsonify({'port':8050,'online':recorder_is_listening()})

@app.server.get('/v0441/download/<session_id>')
def download(session_id):
    if not RUN_ID_RE.fullmatch(session_id):abort(404)
    path=archive_for(WATCH.settings,session_id)
    if not path.is_file():abort(404)
    return send_from_directory(str(path.parent),path.name,as_attachment=True,
                               download_name=path.name,mimetype='application/zip')


def num(row,key):
    try:
        v=float(row.get(key,''))
        return v if math.isfinite(v) else None
    except (TypeError,ValueError,OverflowError):return None


def age_seconds(row,key):
    if not row:return None
    try:
        t=datetime.fromisoformat(str(row[key]).replace('Z','+00:00'))
        return max(0.0,(datetime.now(timezone.utc)-t.astimezone(timezone.utc)).total_seconds())
    except (KeyError,TypeError,ValueError):return None


def age_label(age):
    return f'{age:.1f}s old' if age is not None else 'No data'


def static_accel(name,axes):
    fig=go.Figure()
    for label in axes:
        fig.add_trace(go.Scattergl(x=[],y=[],mode='lines',name=label))
    fig.update_layout(title=name,template='plotly_white',height=310,
                      margin=dict(l=48,r=15,t=46,b=40),uirevision='accel',
                      xaxis_title='Pi4 receive time [UTC]',yaxis_title='g')
    return fig


def series_figure(xs,ys,title,ytitle,axis='ESP32 uptime [s]'):
    fig=go.Figure(go.Scattergl(x=xs,y=ys,mode='lines'))
    fig.update_layout(title=title,template='plotly_white',height=300,
                      margin=dict(l=55,r=14,t=43,b=45),xaxis_title=axis,
                      yaxis_title=ytitle,uirevision='series')
    return fig


def preview_count(rows):
    return len(rows)


def onmap(valid_rows):
    """Plotly MapLibre tiled *online* map; position data never depends on tiles."""
    last=valid_rows[-1][1]
    lat,lon=num(last,'latitude'),num(last,'longitude')
    # Bounds are checked by gps_valid() before this function is called.
    lats=[num(row,'latitude') for _,row in valid_rows]
    lons=[num(row,'longitude') for _,row in valid_rows]
    fig=go.Figure(go.Scattermap(lat=lats,lon=lons,mode='lines+markers',
         marker=dict(size=7,color='#147d72'),name='GNSS route'))
    fig.update_layout(title='GPS � online OpenStreetMap',height=390,
        map=dict(style='open-street-map',center=dict(lat=lat,lon=lon),zoom=14),
        margin=dict(l=5,r=5,t=42,b=5),uirevision='gps-map',showlegend=False)
    return fig


def gps_valid(row):
    lat,lon=num(row,'latitude'),num(row,'longitude')
    return (str(row.get('fix_valid','')).strip().lower() in ('true','1')
       and lat is not None and lon is not None and -90<=lat<=90 and -180<=lon<=180)


def kpi(title,element_id,subtitle=''):
    return html.Div([html.Div(title,className='lbl'),html.Strong('-',id=element_id),
                     html.Small(subtitle)],className='kpi')


def fig_graph(id,fig=None):
    return dcc.Graph(id=id,figure=fig if fig is not None else go.Figure(),
                     config={'displaylogo':False,'scrollZoom':False})


app.layout=html.Div(className='wrap',children=[
    html.Header([html.H2('DAIKIN � Road telemetry v0.4.4.1'),
        html.P('Optimized view � Sensors recorded full-rate � MapLibre online map')]),
    html.Div(className='topbar',children=[
        html.A('Open recording controls (v0.3)',href='/v0441/recorder',target='_blank',className='action'),
        html.Span('Start/Stop controls remain in the original recorder; no embedded second dashboard.'),
        html.Span(id='rec-state'),html.Span(id='recorder-health-label',className='hint')]),
    html.Div(className='kpis',children=[
        kpi('Vehicle GPS speed','gps-speed','NEO-6M � km/h'),
        kpi('Pitot airspeed','pitot-speed','SDP810 � km/h'),
        kpi('Temperature','temperature','BME280 � �C'),
        kpi('Relative humidity','humidity','BME280 � %'),
        kpi('Acceleration age','accel-age','Stale > 4 seconds'),
        kpi('GPS age','gps-age','Satellite data age'),
    ]),
    html.Div(className='twocol',children=[
        html.Section([html.H3('Camera � Pi 5'),html.Iframe(src=ARGS.pi5_video_url,
           title='Pi5 HLS video',style={'width':'100%','height':'390px','border':'none','background':'#111827'}),
           html.Small('Camera recording unchanged; live preview may lag.')],className='card'),
        html.Section([html.H3('GPS route � live online map'),
            html.Div('Map requires internet tiles; GPS speed still works when tiles cannot load.',className='hint'),
            fig_graph('gps-map'),html.Small(id='gps-map-note')],className='card')
    ]),
    html.Div(className='twocol',children=[
        html.Section([fig_graph('accel-plot',static_accel('Acceleration XYZ � 20-second rolling buffer',['X','Y','Z']))],className='card'),
        html.Section([fig_graph('mag-plot',static_accel('Acceleration magnitude � 20-second buffer',['Magnitude']))],className='card')
    ]),
    html.Div(className='twocol',children=[
        html.Section([fig_graph('env-temp')],className='card'),
        html.Section([fig_graph('env-rh')],className='card'),
        html.Section([fig_graph('pitot-airspeed')],className='card'),
        html.Section([html.Div([html.Label('FFT / PSD channel: '),dcc.Dropdown(id='psd-axis',options=[{'label':'X, Y, Z and magnitude','value':'all'},{'label':'X axis','value':'x'},{'label':'Y axis','value':'y'},{'label':'Z axis','value':'z'},{'label':'Magnitude','value':'magnitude'}],value='all',clearable=False,style={'minWidth':'225px'})],style={'display':'flex','gap':'8px','alignItems':'center','flexWrap':'wrap'}),fig_graph('psd-plot'),html.Div(id='psd-note',className='hint')],className='card'),
    ]),
    html.Section(className='card',children=[html.H3('Acquisition and archive health'),
        html.Div(className='statusgrid',children=[
            kpi('Acceleration nominal rate','accel-rate','Recent ESP32 sample intervals'),
            kpi('MPU active sequence gaps','accel-gaps','Within cached recent window'),
            kpi('Pitot sequence gaps','pitot-gaps','Within cached recent window'),
            kpi('GPS fixes','gps-fixes','Recent GPS buffer'),
            kpi('BME280 values','bme-samples','Incremental raw-frame decoder'),
            kpi('Recorder status','legacy-state','v0.3 summary preserved'),
        ]),html.P(id='source-note',className='hint')]),
    html.Section([html.H3('Unified session export'),html.Div(id='export-state'),
                  html.A('Download verified ZIP',id='export-link',href='#',className='action',style={'display':'none'})],className='card'),
    html.Details(className='card',children=[html.Summary('Advanced: beam strain estimate (on demand, unvalidated)'),
        html.P('Not computed during live refresh. An acceleration-only first-mode estimate cannot measure static strain.'),
        html.Div(className='fields',children=[
            html.Label(['Boundary',dcc.Dropdown(id='beam-boundary',options=[
              {'label':'Fixed-fixed (idealized)','value':'fixed_fixed'},
              {'label':'Simply supported','value':'simply_supported'},
              {'label':'Cantilever','value':'cantilever'}],value='fixed_fixed')]),
            html.Label(['Span L (m)',dcc.Input(id='beam-L',type='number',value=0.330)]),
            html.Label(['Thickness h (m)',dcc.Input(id='beam-h',type='number',value=0.020)]),
            html.Label(['Sensor x (m)',dcc.Input(id='beam-xs',type='number',value=0.180)]),
            html.Label(['Strain x (m)',dcc.Input(id='beam-xt',type='number',value=0.165)]),
            html.Label(['Measured f� (Hz)',dcc.Input(id='beam-fn',type='number',value=24)]),
            html.Label(['Axis',dcc.Dropdown(id='beam-axis',options=[{'label':x.upper(),'value':x} for x in 'xyz'],value='z')]),
        ]),html.Button('Calculate on recorded/recent window',id='calc-strain',n_clicks=0),
        html.Div(id='strain-note'),fig_graph('strain-plot')]),
    html.P('v0.4.4.1 candidate. Online GPS map needs internet access. Data age refers to Pi4 arrival time. '
          'Strain remains an unvalidated model estimate; video is not frame-synchronized.',className='footer'),
    dcc.Store(id='acc-cursor',data={'run':'','cursor':0}),
    dcc.Store(id='map-cursor',data={'cursor':None}),
    dcc.Interval(id='recorder-probe',interval=5000),
    dcc.Interval(id='fast',interval=1500,n_intervals=0),
    dcc.Interval(id='medium',interval=3000,n_intervals=0),
    dcc.Interval(id='map-tick',interval=6000,n_intervals=0),
    dcc.Interval(id='slow',interval=10000,n_intervals=0),
])

app.index_string='''<!DOCTYPE html><html><head>{%metas%}<title>{%title%}</title>{%favicon%}{%css%}<style>
body{font-family:system-ui,-apple-system,Arial;background:#f3f6fb;color:#15263d;margin:0}
.wrap{max-width:1560px;margin:auto;padding:18px}
header h2{margin:2px 0 4px} header p,.hint,.footer,small{color:#68788d;font-size:12px}
.topbar,.card,.kpi{background:white;border-radius:10px;padding:14px;box-shadow:0 1px 5px #15263d13}
.topbar{display:flex;align-items:center;flex-wrap:wrap;gap:14px;margin:14px 0}
.action{background:#126a82;padding:8px 13px;border-radius:6px;text-decoration:none;color:white;font-weight:600}
.kpis{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px;margin:12px 0}
.kpi{display:flex;flex-direction:column;gap:5px;box-shadow:none;border:1px solid #e8edf4}
.lbl{font-size:12px;color:#6b7a8c}.kpi strong{font-size:22px}
.twocol{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:12px 0}
.card{margin:12px 0}.card h3{margin:3px 0 12px}
.statusgrid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.fields{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:15px 0}
.fields label{display:flex;flex-direction:column;gap:6px;font-size:12px}.fields input{min-height:30px}
.footer{padding:12px}@media(max-width:1050px){.kpis{grid-template-columns:repeat(3,1fr)}.twocol{grid-template-columns:1fr}}
@media(max-width:620px){.kpis,.statusgrid{grid-template-columns:repeat(2,1fr)}.fields{grid-template-columns:1fr}}
</style></head><body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>'''


@app.callback(Output('recorder-health-label','children'),Input('recorder-probe','n_intervals'))
def probe_recorder(_n):
    return ('Recorder :8050 ONLINE' if recorder_is_listening() else
            'Recorder :8050 OFFLINE - click for startup instructions')


@app.callback(Output('accel-plot','extendData'),Output('mag-plot','extendData'),
              Output('acc-cursor','data'), Input('fast','n_intervals'),State('acc-cursor','data'))
def accelerate(_n,store):
    store=store or {}
    run,items=CACHE.new_acceleration(store.get('cursor'),store.get('run'),n=500)
    if not items:return no_update,no_update,no_update
    times=[];axes=[[],[],[]];mags=[]
    for _,row in items:
        x,y,z=[num(row,k) for k in ('ax_g','ay_g','az_g')]
        if None in (x,y,z) or not row.get('recv_utc'):continue
        times.append(row['recv_utc']);axes[0].append(x);axes[1].append(y);axes[2].append(z)
        mags.append(math.sqrt(x*x+y*y+z*z))
    if not times:return no_update,no_update,{'run':run,'cursor':items[-1][0]}
    xyz=[{'x':[times]*3,'y':axes},[0,1,2],2000]
    magnitude=[{'x':[times],'y':[mags]},[0],2000]
    return xyz,magnitude,{'run':run,'cursor':items[-1][0]}


@app.callback(Output('gps-speed','children'),Output('pitot-speed','children'),
    Output('temperature','children'),Output('humidity','children'),
    Output('accel-age','children'),Output('gps-age','children'),
    Output('env-temp','figure'),Output('env-rh','figure'),
    Output('pitot-airspeed','figure'),Output('rec-state','children'),
    Input('medium','n_intervals'))
def medium(_n):
    s=CACHE.snapshot(accel=1,gps=2,pitot=700)
    a=s['accel'][-1][1] if s['accel'] else None
    gps=s['gps'][-1][1] if s['gps'] else None
    p=s['pitot'][-1][1] if s['pitot'] else None
    e=s['env'];lastenv=e[-1] if e else {}
    at=age_seconds(a,'recv_utc');gt=age_seconds(gps,'received_utc')
    gv=num(gps or {},'speed_kmph')
    pv=num(p or {},'airspeed_kmh')
    # Do not make stale readings look live.
    speed=f'{gv:.1f} km/h' if gv is not None and gt is not None and gt<10 else 'STALE / -'
    p_age=age_seconds(p,'received_utc')
    air=f'{pv:.1f} km/h' if pv is not None and p_age is not None and p_age<10 else 'STALE / -'
    temperature=num(lastenv,'temp_c');humidity=num(lastenv,'humidity_pct')
    envx=[row['sample_us']/1e6 for row in e if num(row,'temp_c') is not None]
    envt=[row['temp_c'] for row in e if num(row,'temp_c') is not None]
    rhx=[row['sample_us']/1e6 for row in e if num(row,'humidity_pct') is not None]
    rh=[row['humidity_pct'] for row in e if num(row,'humidity_pct') is not None]
    prow=[r for _,r in s['pitot'] if num(r,'airspeed_kmh') is not None]
    pfig=series_figure([r['received_utc'] for r in prow],
         [num(r,'airspeed_kmh') for r in prow],'Pitot airspeed','km/h','Pi4 receive time [UTC]')
    # Source live-vs-history is indicated by actual arrival age.
    if at is not None and at<4:
        recording='MPU live (new samples arriving)'
    elif s['run']:
        recording='MPU not currently updating � last run '+s['run']
    else:
        recording='No acceleration run found'
    return (speed,air,
      f'{temperature:.2f} �C' if temperature is not None else '-',
      f'{humidity:.1f} %' if humidity is not None else '-',
      age_label(at),age_label(gt),
      series_figure(envx,envt,'BME280 temperature','�C'),
      series_figure(rhx,rh,'BME280 relative humidity','%'),pfig,recording)


@app.callback(Output('gps-map','figure'),Output('gps-map-note','children'),
              Output('map-cursor','data'),Input('map-tick','n_intervals'),State('map-cursor','data'))
def map_callback(_n,cursor):
    s=CACHE.snapshot(accel=0,gps=1600,pitot=0,env=False)
    good=[(i,r) for i,r in s['gps'] if gps_valid(r)]
    if not good:
        f=go.Figure()
        f.update_layout(title='GPS � waiting for valid fix',height=390,
            annotations=[dict(text='No valid coordinates in recent GPS buffer',xref='paper',yref='paper',x=.5,y=.5,showarrow=False)])
        return f,'Valid GPS position required; speed acquisition is independent.',{'cursor':None}
    last_id=good[-1][0]
    if cursor and cursor.get('cursor')==last_id:
        return no_update,no_update,no_update
    good=good[-600:]
    try:
        f=onmap(good)
    except Exception as exc:
        LOG.exception('Map render preparation failed')
        return no_update,f'GPS available, but map generation failed: {exc}',{'cursor':last_id}
    return f,f'{len(good)} valid fixes plotted. Online OSM tiles require hotspot internet.',{'cursor':last_id}


@app.callback(Output('psd-plot','figure'),Output('psd-note','children'),Output('accel-rate','children'),
    Output('accel-gaps','children'),Output('pitot-gaps','children'),
    Output('gps-fixes','children'),Output('bme-samples','children'),
    Output('legacy-state','children'),Output('source-note','children'),
    Output('export-state','children'),Output('export-link','href'),Output('export-link','style'),
    Input('slow','n_intervals'),Input('psd-axis','value'))
def slow(_n,psd_axis):
    s=CACHE.snapshot(accel=4096,gps=1500,pitot=2000)
    rows=[r for _,r in s['accel']]
    psd,fs,reason,psd_details=psd_from_rows(rows,selected=psd_axis)
    gaps='-'
    if len(rows)>1:
        seq=[num(r,'stream_seq') for r in rows]
        boots=[str(r.get('boot_id','')) for r in rows]
        diffs=[seq[i]-seq[i-1] for i in range(1,len(seq)) if seq[i] is not None
               and seq[i-1] is not None and boots[i]==boots[i-1]]
        gaps=str(int(sum(max(0,d-1) for d in diffs if d>1)))
    pit=[r for _,r in s['pitot']]
    seq=[num(r,'seq') for r in pit]
    pits=sum(max(0,seq[i]-seq[i-1]-1) for i in range(1,len(seq))
             if seq[i] is not None and seq[i-1] is not None and seq[i]>seq[i-1]+1)
    fixes=sum(gps_valid(r) for _,r in s['gps'])
    run=Path(s['run_path']) if s['run_path'] else None
    state='-'
    if run:
        f=run/'summary.json'
        if f.exists():
            try:state=json.loads(f.read_text()).get('status','COMPLETED')
            except (OSError,ValueError):state='COMPLETED?'
        else:state='RECORDING / UNFINALIZED'
    watch=WATCH.snapshot()
    status=f"{watch['run'] or 'No run'} | {watch['phase']} | {watch['details']}"
    linkok=watch['phase']=='Ready' and watch['run']==s['run']
    note=('Recording: '+(s['run'] or 'none')+' | live GPS/Pitot not necessarily the same '
          'time window as latest acceleration. Full-rate records are preserved.')
    if s['errors']:note+=' | Reader error: '+s['errors'][-1]
    return (psd,('PSD: '+reason+' | '+str(psd_details.get('peaks_hz',{})) if reason=='OK' else 'PSD: '+reason),f'{fs:.2f} Hz' if fs else 'n/a',gaps,str(int(pits)),
      f'{fixes} / {len(s["gps"])}',str(len(s['env'])),state,note,status,
      '/v0441/download/'+watch['run'] if linkok else '#',
      {'display':'inline-block'} if linkok else {'display':'none'})


@app.callback(Output('strain-note','children'),Output('strain-plot','figure'),
 Input('calc-strain','n_clicks'),State('beam-boundary','value'),State('beam-L','value'),
 State('beam-h','value'),State('beam-xs','value'),State('beam-xt','value'),
 State('beam-fn','value'),State('beam-axis','value'),prevent_initial_call=True)
def calculate_strain(n,boundary,L,h,xs,xt,fn,axis):
    from strain_model import BeamModel,estimate_microstrain
    s=CACHE.snapshot(accel=5000,gps=0,pitot=0,env=False)
    rows=[r for _,r in s['accel']]
    try:
        if len(rows)<400:raise ValueError('At least four seconds of acceleration required')
        us=np.array([float(r['esp_us']) for r in rows])
        dt=np.diff(us);dt=dt[(dt>0)&(dt<100000)]
        if len(dt)<50:raise ValueError('Insufficient sample timestamps')
        fs=1e6/np.median(dt)
        a=np.array([float(r[f'a{axis}_g']) for r in rows])
        model=BeamModel(str(boundary),float(L),float(h),float(xs),float(xt),float(fn))
        strain=estimate_microstrain(a,fs,model)
        f=series_figure((np.arange(len(strain))/fs).tolist(),strain.tolist(),
            'Model-estimated dynamic strain (UNVALIDATED)','microstrain [�e]','Window elapsed time [s]')
        return f'Model only; f�={fn} Hz; fs={fs:.2f} Hz; not a strain-gauge measurement.',f
    except (KeyError,ValueError,TypeError,OverflowError) as exc:
        return f'Estimate unavailable: {exc}',go.Figure()


if __name__=='__main__':
    from plotly.graph_objects import Scattermap
    CACHE.start()
    WATCH.start()
    LOG.info('DAIKIN v0.4.4.1 candidate on port %s; older dashboards untouched',ARGS.port)
    app.run(host=ARGS.host,port=ARGS.port,debug=False)
