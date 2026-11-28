"""Unvalidated first-mode Euler-Bernoulli dynamic strain estimator for DAIKIN.

This is a MODEL ESTIMATE, not a strain-gauge measurement. Static strain is
unobservable from acceleration alone. Input acceleration must be in g and
approximately uniformly sampled. Acceleration axis must align with beam bending.
"""
from dataclasses import dataclass
from math import cosh, cos, sinh, sin, pi
import numpy as np
from scipy.signal import butter, sosfiltfilt

G0 = 9.80665
LAMBDA_CANTILEVER = 1.875104068711961


@dataclass(frozen=True)
class BeamModel:
    boundary: str            # cantilever or simply_supported
    length_m: float          # beam span
    thickness_m: float       # section thickness in bending direction
    sensor_x_m: float        # accelerometer station from left/fixed support
    strain_x_m: float        # strain evaluation station
    first_mode_hz: float     # independently measured/FEA-validated f1
    band_fraction: float = 0.25


def mode_shape_and_curvature(x_m, model):
    L = model.length_m
    if model.boundary == 'simply_supported':
        phi = sin(pi * x_m / L)
        d2phi = -(pi / L)**2 * phi
    elif model.boundary == 'cantilever':
        beta = LAMBDA_CANTILEVER / L
        lam = LAMBDA_CANTILEVER
        sigma = (cosh(lam) + cos(lam)) / (sinh(lam) + sin(lam))
        p = beta*x_m
        phi = cosh(p) - cos(p) - sigma*(sinh(p)-sin(p))
        d2phi = beta**2 * (cosh(p) + cos(p) - sigma*(sinh(p) + sin(p)))
    elif model.boundary == 'fixed_fixed':
        lam = 4.730040744862704
        beta = lam / L
        sigma = (cosh(lam) - cos(lam)) / (sinh(lam) - sin(lam))
        p = beta * x_m
        phi = cosh(p) - cos(p) - sigma * (sinh(p) - sin(p))
        d2phi = beta**2 * (cosh(p) + cos(p) - sigma*(sinh(p) + sin(p)))
    else:
        raise ValueError('boundary must be cantilever, simply_supported, or fixed_fixed')
    return phi, d2phi


def estimate_microstrain(acceleration_g, sample_rate_hz, model: BeamModel):
    """Return *dynamic*, first-mode-only bending strain estimate [microstrain].

    Method: isolate measured first-mode acceleration a_s ~= phi_s*q_ddot,
    assume harmonic modal response q ~= -q_ddot / omega_1^2,
    then surface strain ~= -z * phi''_target * q.
    No static strain, unknown higher modes and support motion are recovered.
    """
    a = np.asarray(acceleration_g, dtype=float)
    fs = float(sample_rate_hz)
    if not (np.isfinite(a).all() and np.isfinite(fs) and fs > 0):
        raise ValueError('Acceleration must be finite with positive sample rate')
    if a.ndim != 1 or len(a) < max(100, int(3*fs)):
        raise ValueError('Need at least 3 seconds and 100 samples')
    L, h, xs, xt, fn = (model.length_m, model.thickness_m,
                         model.sensor_x_m, model.strain_x_m, model.first_mode_hz)
    if not (L > 0 and h > 0 and 0 <= xs <= L and 0 <= xt <= L):
        raise ValueError('Invalid beam geometry or sensor station')
    if not (fn > 0 and 0.05 <= model.band_fraction <= 0.5):
        raise ValueError('Invalid modal frequency or band fraction')
    lo = fn*(1-model.band_fraction)
    hi = fn*(1+model.band_fraction)
    if not (0.2 < lo < hi < 0.45*fs):
        raise ValueError('First mode band is outside sensor bandwidth')
    phi_s, _ = mode_shape_and_curvature(xs, model)
    _, curvature_t = mode_shape_and_curvature(xt, model)
    if abs(phi_s) < 0.08:
        raise ValueError('Accelerometer is too close to a mode-shape node')
    sos = butter(3, [lo, hi], btype='bandpass', fs=fs, output='sos')
    acceleration_filtered_mps2 = sosfiltfilt(sos, (a-np.mean(a))*G0)
    omega = 2*pi*fn
    q = -acceleration_filtered_mps2/(omega**2 * phi_s)
    microstrain = (-0.5*h*curvature_t*q)*1e6
    return microstrain
