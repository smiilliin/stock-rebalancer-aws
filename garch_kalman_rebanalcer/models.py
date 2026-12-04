from dataclasses import dataclass


@dataclass(frozen=True)
class GarchTParameters:
    mu: float
    omega: float
    alpha: float
    beta: float
    df: float


@dataclass(frozen=True)
class GarchTForecast:
    mu: float
    variance: float
    df: float
    scale: float


@dataclass(frozen=True)
class KalmanParameters:
    phi: float
    q: float
    r: float
    initial_x: float
    initial_p: float


@dataclass(frozen=True)
class KalmanUpdate:
    state: float
    state_variance: float
    gain: float
    observation: float
