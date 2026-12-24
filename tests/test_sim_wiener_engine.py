"""重建引擎的数值回归测试：用照明参数已知的合成数据检查 SIM Wiener 重建。

覆盖四个曾经出错的环节：边带互相关保留复数、亚像素频率搜索的方向、逐帧亮度校正、取实部后截零。
在 CPU 上运行，需要 torch 和 scipy；有 CUDA 时另外核对显卡与 CPU 的结果一致。
测试直接调用引擎的内部函数。换用新版引擎后若报 AttributeError 或 TypeError，是函数改了名或参数，改这里的调用即可，不是数值错误。
"""

from __future__ import annotations

import importlib
import warnings
from pathlib import Path

import numpy as np
import pytest


SIZE = 128  # 原始图边长；合成时引擎会把它补零到 512
FULL = 512
SCALE = FULL // SIZE
CUTOFF = 190.0  # 检测 OTF 截止频率，512 频谱格
SHIFTS = ((10.37, 136.02), (123.59, 58.66), (-112.31, 77.84))  # 三个方向的条纹频率（行、列），512 频谱格
MODULATION = (0.8, 0.7, 0.75)
PHASES = (0.4, -0.9, 2.2)  # 三个方向的初相位
DRIFT = np.array([1.0, 0.9, 1.1, 1.05, 0.85, 1.0, 1.15, 0.95, 1.0])[:, None, None]  # 九帧的亮度漂移


@pytest.fixture
def engine(monkeypatch):
    pytest.importorskip("torch")
    pytest.importorskip("scipy")
    folder = Path(__file__).resolve().parents[1] / "reconstruction"
    monkeypatch.syspath_prepend(str(folder))
    return importlib.import_module("sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup")


def _grid(n):
    axis = np.arange(n) - n // 2
    return np.meshgrid(axis, axis, indexing="ij")


def _otf(n, cutoff):
    v = np.clip(np.hypot(*_grid(n)) / cutoff, 0, 1)
    return 2 / np.pi * (np.arccos(v) - v * np.sqrt(1 - v * v))


def _fft(x):
    return np.fft.fftshift(np.fft.fft2(np.fft.ifftshift(x)))


def _ifft(x):
    return np.fft.fftshift(np.fft.ifft2(np.fft.ifftshift(x)))


def _filaments(seed=3):
    """弯曲细丝，四周留黑边；画在两倍网格上，避免条纹与样品的乘积混叠。"""
    rng = np.random.default_rng(seed)
    fine = 2 * SIZE
    sample = np.zeros((fine, fine))
    for _ in range(40):
        angle = rng.uniform(0, 2 * np.pi) + np.cumsum(rng.normal(0, 0.03, 300))
        row = rng.uniform(40, fine - 40) + np.cumsum(np.sin(angle)) * 0.5
        col = rng.uniform(40, fine - 40) + np.cumsum(np.cos(angle)) * 0.5
        inside = (row > 24) & (row < fine - 25) & (col > 24) & (col < fine - 25)
        np.add.at(sample, (row[inside].astype(int), col[inside].astype(int)), 1.0)
    return sample


def _beads():
    """六颗荧光珠。"""
    sample = np.zeros((2 * SIZE, 2 * SIZE))
    for row, col in ((70, 90), (95, 180), (128, 121), (150, 66), (171, 140), (190, 195)):
        sample[row, col] = 1.0
    return sample


def _simulate(phases=PHASES, sample=None, steps=(1, 1, 1)):
    """九帧原始图：三方向，相移步长比例为 steps（一圈 360°），初相位以图像中心像素为原点。"""
    sample = _filaments() if sample is None else sample
    fine = 2 * SIZE
    rows, cols = _grid(fine)
    band = slice(SIZE // 2, SIZE // 2 + SIZE)
    otf = _otf(SIZE, CUTOFF / SCALE)
    frames = []
    for (p_row, p_col), phase, depth in zip(SHIFTS, phases, MODULATION):
        for step in 2 * np.pi * np.cumsum([0, *steps[:2]]) / sum(steps):
            stripes = 1 + depth * np.cos(2 * np.pi * (p_row * rows + p_col * cols) / SCALE / fine + phase + step)
            frames.append(_ifft(_fft(sample * stripes)[band, band] * otf).real)
    frames = np.stack(frames)
    return 1000 * frames / frames.max()


def _reconstructor(engine, device="cpu", dtype="double", **options):
    values = dict(
        theta_ratio=(1, 1, 1), avg_groups=1, pixel_size_nm=65.0, excitation_na=1.0, wavelength_nm=488,
        use_background=False, fail_on_low_r2=False, warn_on_low_r2=False, dtype=dtype, profile_timing=False,
    )
    values.update(options)
    cfg = engine.SIMWienerOptions(**values)
    reconstructor = engine.SIMWienerGPUReconstructor(device=device, dtype=dtype)
    reconstructor.cfg = cfg
    return reconstructor, cfg


def _tensor(engine, reconstructor, value):
    return engine.torch.as_tensor(np.asarray(value), device=reconstructor.device, dtype=reconstructor.real_dtype)


def _estimate_shifts(engine, raw, device="cpu", dtype="single"):
    """引擎估出的三个条纹频率，换算成与 SHIFTS 相同的 512 频谱格。"""
    reconstructor, cfg = _reconstructor(engine, device, dtype, min_otf_size=SIZE)
    info = {"num_frames": 9, "height": SIZE, "width": SIZE}
    param = reconstructor._estimate_parameters(
        cfg, info, _tensor(engine, reconstructor, raw), _tensor(engine, reconstructor, _otf(SIZE, CUTOFF / SCALE)), ""
    )
    rows, cols = param["zuobiaox"].cpu().numpy(), param["zuobiaoy"].cpu().numpy()
    return np.array([[SIZE - rows[i], SIZE - cols[i]] for i in (1, 4, 7)]) * SCALE


def _reconstruct_with_known_parameters(engine, raw, background=None, device="cpu", steps=(1, 1, 1)):
    """频率、相位、调制度全部给真值，只检查合成这一步。"""
    reconstructor, cfg = _reconstructor(
        engine, device, use_background=background is not None, recon_group_batch=2, theta_ratio=steps
    )
    rows, cols = np.full(9, float(FULL)), np.full(9, float(FULL))
    c6, angle6 = np.zeros(6), np.zeros(6)
    for i, ((p_row, p_col), phase, depth) in enumerate(zip(SHIFTS, PHASES, MODULATION)):
        rows[3 * i + 1], rows[3 * i + 2] = FULL - p_row, FULL + p_row
        cols[3 * i + 1], cols[3 * i + 2] = FULL - p_col, FULL + p_col
        c6[2 * i:2 * i + 2] = depth / 2
        angle6[2 * i:2 * i + 2] = phase, -phase
    tensor = lambda value: _tensor(engine, reconstructor, value)
    images, _, _, _ = reconstructor._wiener_reconstruct_with_saved_params(
        cfg,
        {"num_frames": raw.shape[0], "height": SIZE, "width": SIZE},
        tensor(raw),
        tensor(_otf(FULL, CUTOFF)),
        None if background is None else tensor(background),
        {"n": tensor(float(FULL)), "zuobiaox": tensor(rows), "zuobiaoy": tensor(cols)},
        {"c6": tensor(c6), "angle6": tensor(angle6), "R2_angles": tensor(np.ones(6))},
    )
    return images.cpu().numpy()


def _reconstruct_with_estimated_parameters(engine, raw):
    """频率、相位、调制度都由引擎从原始图估计，与界面采集时相同。"""
    reconstructor, cfg = _reconstructor(engine, min_otf_size=SIZE)
    info = {"num_frames": raw.shape[0], "height": SIZE, "width": SIZE}
    raw, otf = _tensor(engine, reconstructor, raw), _otf(SIZE, CUTOFF / SCALE)
    param = reconstructor._estimate_parameters(cfg, info, raw, _tensor(engine, reconstructor, otf), "")
    otf = _tensor(engine, reconstructor, _otf(FULL, CUTOFF))
    images, _, _, _ = reconstructor._wiener_reconstruct(cfg, info, raw, otf, None, param)
    return images.cpu().numpy()


RECONSTRUCTIONS = [_reconstruct_with_known_parameters, _reconstruct_with_estimated_parameters]


def _relative_difference(image, reference):
    """两图各除以自身平均值后的相对均方根差。"""
    image, reference = image / image.mean(), reference / reference.mean()
    return np.sqrt(np.mean((image - reference) ** 2) / np.mean(reference ** 2))


def test_cross_correlation_keeps_the_complex_value(engine):
    rng = np.random.default_rng(0)
    a, b = (rng.normal(size=(5, 5)) + 1j * rng.normal(size=(5, 5)) for _ in range(2))
    result = engine._full_fft_corr(engine.torch.as_tensor(a), engine.torch.as_tensor(b)).numpy()
    # 输出正中（零位移）等于两图翻转后逐点相乘之和
    assert result[4, 4] == pytest.approx(np.sum(a * b[::-1, ::-1]))


@pytest.mark.parametrize("phases", [PHASES, (np.pi / 2, np.pi / 2, np.pi / 2)])
def test_stripe_frequency_is_found_for_any_starting_phase(engine, phases):
    found = _estimate_shifts(engine, _simulate(phases))
    error = np.hypot(*(found - np.array(SHIFTS)).T) / SCALE  # 换回原始图的频谱格
    # 这么小的图本身约有 0.05 格偏差；搜索方向或复数相关出错时，误差在 0.17 格以上
    assert error.max() < 0.1


def test_subpixel_search_reaches_a_tilted_peak_despite_rounding(engine, monkeypatch):
    # 用峰位已知的二次曲面代替重叠分数，单独检查搜索过程。两个坐标互相牵连，一个移动后另一个的上升方向会反过来；
    # 分数取整到 1e-6，与 single 精度下的舍入误差同量级。每个整数格旁都有一个相同的峰，偏移为 peak。
    peak = (0.37, 0.85)

    def score(self, kx, ky, *unused):
        u, v = ((k * SIZE / np.pi - offset + 0.5) % 1 - 0.5 for k, offset in zip((ky, kx), peak))
        return round(1 - 0.5 * (u * u + 1.2 * u * v + v * v), 6)

    monkeypatch.setattr(engine.SIMWienerGPUReconstructor, "_overlap_score_from_spatial", score)
    found = -_estimate_shifts(engine, _simulate()) / SCALE % 1
    np.testing.assert_allclose(found, np.tile(peak, (3, 1)), atol=0.01)


@pytest.mark.parametrize("reconstruct", RECONSTRUCTIONS)
def test_frame_brightness_drift_is_corrected(engine, reconstruct):
    raw = _simulate()
    difference = _relative_difference(reconstruct(engine, raw * DRIFT), reconstruct(engine, raw))
    assert difference < 0.05  # 不校正时约为 0.19


def test_brightness_is_equalized_after_background_subtraction(engine):
    raw = _simulate() * DRIFT
    background = np.full((SIZE, SIZE), 100.0)
    plain = _reconstruct_with_known_parameters(engine, raw)
    offset = _reconstruct_with_known_parameters(engine, raw + background, background)
    np.testing.assert_allclose(offset, plain, atol=1e-6 * plain.max())


@pytest.mark.parametrize("steps", [(1, 1, 1), (4, 4, 3)])
def test_sparse_sample_is_not_mistaken_for_brightness_drift(engine, monkeypatch, steps):
    # 条纹落点不同，没有漂移时各帧总强度也会差几成，不应被拉平
    raw = _simulate(sample=_beads(), steps=steps)
    means = raw.mean(axis=(1, 2))
    assert means.max() / means.min() > 1.3
    equalized = _reconstruct_with_known_parameters(engine, raw, steps=steps)
    monkeypatch.setattr(engine.SIMWienerGPUReconstructor, "_equalize_frames", lambda self, d, *args: d)
    untouched = _reconstruct_with_known_parameters(engine, raw, steps=steps)
    assert _relative_difference(equalized, untouched) < 1e-6  # 等步进时若直接拉平各帧，约为 0.19


def test_brightness_between_directions_is_equalized_even_for_sparse_samples(engine):
    raw = _simulate(sample=_beads())
    uneven = raw * np.repeat([1.0, 0.8, 1.2], 3)[:, None, None]
    difference = _relative_difference(*(_reconstruct_with_known_parameters(engine, frames) for frames in (uneven, raw)))
    assert difference < 1e-6


@pytest.mark.parametrize("reconstruct", RECONSTRUCTIONS)
def test_negative_ripples_are_clipped_not_folded(engine, reconstruct):
    image = reconstruct(engine, _simulate())
    assert image.min() == 0
    assert np.mean(image == 0) > 0.05  # 取绝对值时不会出现成片的零


def test_dark_frames_leave_their_group_unscaled_and_warn(engine, monkeypatch):
    good = _simulate() * DRIFT
    missing, negative = good.copy(), good.copy()
    missing[4] = 0  # 缺帧
    negative[4] *= -1  # 背景扣过头
    stack = np.concatenate([good, missing, negative])
    with pytest.warns(UserWarning, match="equalization skipped"):
        groups = _reconstruct_with_known_parameters(engine, stack)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # 正常的帧不应有警告
        alone = _reconstruct_with_known_parameters(engine, good)[0]
    np.testing.assert_allclose(groups[0], alone, atol=1e-6 * alone.max())  # 同批里正常的那组照常校正
    monkeypatch.setattr(engine.SIMWienerGPUReconstructor, "_equalize_frames", lambda self, d, *args: d)
    untouched = _reconstruct_with_known_parameters(engine, stack)
    np.testing.assert_allclose(groups[1:], untouched[1:], atol=1e-6 * alone.max())


def test_cuda_and_cpu_agree(engine):
    if not engine.torch.cuda.is_available():
        pytest.skip("CUDA is not available")
    raw = _simulate()
    difference = _estimate_shifts(engine, raw, "cuda") - _estimate_shifts(engine, raw, "cpu")
    assert np.abs(difference).max() / SCALE < 0.02
    on_cuda, on_cpu = (_reconstruct_with_known_parameters(engine, raw, device=name) for name in ("cuda", "cpu"))
    np.testing.assert_allclose(on_cuda, on_cpu, atol=1e-6 * on_cpu.max())
