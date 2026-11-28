"""FFT-based Welch PSD of sampled MPU-6500 accelerations (unvalidated physics).

Does not modify the acquired records. Rejects discontinuities instead of treating
missing samples or ESP32 reboot boundaries as uniformly sampled observations.
"""
from __future__ import annotations
import math
import numpy as np
import plotly.graph_objects as go
from scipy.signal import welch

AXES=('x','y','z')

def _numeric(value):
    try:
        x=float(value)
        return x if math.isfinite(x) else None
    except (TypeError,ValueError,OverflowError):
        return None

def psd_from_rows(rows, selected='all', *, min_samples=256, nperseg=2048):
    """Return (figure, fs or None, reason, details) from CSV row dictionaries.

    `esp_us` is the ESP32 sample time, *not* Pi4 reception time. The routine
    isolates the longest recent contiguous sample segment, discarding gaps and
    changes of boot ID before calling Welch. This avoids spurious FFT timing.
    """
    fig=go.Figure()
    fig.update_layout(title='MPU-6500 PSD � Welch FFT',height=300,
        template='plotly_white',margin=dict(l=55,r=15,t=48,b=50),
        xaxis_title='Frequency [Hz]',yaxis_title='PSD [g�/Hz] (log scale)',
        yaxis_type='log',legend=dict(orientation='h',y=1.22),
        uirevision='psd',showlegend=True)
    selected=selected if selected in ('all','x','y','z','magnitude') else 'all'
    parsed=[]
    for row in rows:
        stamp=_numeric(row.get('esp_us'))
        xyz=[_numeric(row.get(f'a{a}_g')) for a in AXES]
        if stamp is None or any(x is None for x in xyz):
            parsed.append(None)
        else:
            parsed.append((int(stamp), tuple(xyz), str(row.get('boot_id',''))))
    if len(parsed)<min_samples:
        return fig,None,f'Waiting for at least {min_samples} acceleration samples',{'input_rows':len(parsed)}

    good_diffs=[]
    for a,b in zip(parsed,parsed[1:]):
        if a is None or b is None or a[2]!=b[2]:continue
        dt=b[0]-a[0]
        if 5000<=dt<=20000:good_diffs.append(dt)
    if len(good_diffs)<min_samples//2:
        return fig,None,'Insufficient valid ESP32 sample intervals',{'valid_intervals':len(good_diffs)}
    period=float(np.median(good_diffs))
    fs=1e6/period
    if not 80<=fs<=120:
        return fig,fs,f'Unexpected sample rate: {fs:.2f} Hz',{'valid_intervals':len(good_diffs)}

    # Continuous segments avoid inserting missing/reordered samples into FFT.
    segments=[]; segment=[];prev=None
    for current in parsed:
        contiguous=(current is not None and prev is not None
            and current[2]==prev[2]
            and period*0.55<=current[0]-prev[0]<=period*1.45)
        if not contiguous and segment:
            segments.append(segment);segment=[]
        if current is not None:segment.append(current)
        prev=current
    if segment:segments.append(segment)
    segment=max(segments,key=len,default=[])
    if len(segment)<min_samples:
        return fig,fs,(f'Longest continuous interval has {len(segment)} samples; '
                       f'need {min_samples}'),{'continuous_samples':len(segment)}
    segment=segment[-max(nperseg*2,4096):]
    xv=np.array([entry[1] for entry in segment],dtype=np.float64)
    values={'x':xv[:,0],'y':xv[:,1],'z':xv[:,2],
            'magnitude':np.linalg.norm(xv,axis=1)}
    names=('x','y','z','magnitude') if selected=='all' else (selected,)
    colors={'x':'#596dff','y':'#ff7648','z':'#009e83','magnitude':'#8056be'}
    peaks={}
    for name in names:
        arr=values[name]
        frequencies, psd=welch(arr,fs=fs,detrend='constant',
            nperseg=min(nperseg,len(arr)),noverlap=min(nperseg,len(arr))//2)
        positive=np.where(psd>0,psd,np.nan)
        fig.add_trace(go.Scattergl(x=frequencies,y=positive,name=name.upper(),
            mode='lines',line=dict(color=colors[name],width=1.6)))
        band=(frequencies>=1.0)&(frequencies<=min(49.0,fs/2))
        if band.any():
            p=np.nan_to_num(psd[band],nan=0.0)
            peaks[name]=round(float(frequencies[band][int(np.argmax(p))]),3)
    fig.add_vline(x=24.0,line_dash='dot',line_color='gray',opacity=0.6,
                  annotation_text='24 Hz candidate',annotation_position='top left')
    fig.update_xaxes(range=[0,fs/2])
    details={'input_rows':len(parsed),'continuous_samples':len(segment),
             'valid_intervals':len(good_diffs),'peaks_hz':peaks}
    return fig,fs,'OK',details
