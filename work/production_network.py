"""生产网络入门实验。运行 python3 production_network.py，依赖 NumPy。

依据 Acemoglu 等 (2012) 第 2 节式 (3) 和 (4)
https://doi.org/10.3982/ECTA9623
以下使用人造采购网络。冲击是原文的对数劳动增进型生产率冲击。
各行业冲击独立、标准差为 1，输出为总产出对数的标准差。
"""
import numpy as np


def influence(W, alpha):
    """W[i, j] 表示 i 对 j 的采购占 i 中间品采购总额的份额。"""
    n = len(W)
    assert W.shape == (n, n) and 0 < alpha < 1
    assert np.all(W >= 0) and np.allclose(W.sum(axis=1), 1)
    v = np.linalg.solve(np.eye(n) - (1 - alpha) * W.T, np.full(n, alpha/n))
    assert np.isclose(v.sum(), 1) and np.all(v >= 0)
    return v


def compare(n, c=0.6, alpha=0.5):
    uniform = np.full((n, n), 1/n)
    ring = np.roll(np.eye(n), 1, axis=1)
    common = (1-c) * uniform
    common[:, 0] += c  # 所有行业把 c 的份额指定给 0 号行业，余下平均采购
    q = (1-alpha) * c
    for label, W in [('平均', uniform), ('单一供应商环形', ring), ('共同上游', common)]:
        v = influence(W, alpha)
        risk = np.linalg.norm(v)
        target = np.sqrt(q*q + (1-q*q)/n) if label == '共同上游' else 1/np.sqrt(n)
        np.testing.assert_allclose(risk, target)
        print(f'{n:4d}  {label}  理论波动 {risk:.4f}  最大行业权重 {v.max():.4f}')
        if n == 100:
            rng = np.random.default_rng(2026)
            simulated = np.concatenate([rng.standard_normal((1000, n)) @ v for _ in range(50)])
            print(f'      5 万次模拟的标准差 {simulated.std():.4f}')


if __name__ == '__main__':
    for size in [10, 100, 1000]:
        compare(size)

# 进一步练习
# 1. 环形中每家只向一家采购。为什么它的结果和平均采购相同？证明列和等于 1 就足够。
# 2. 用 c = n ** (-0.25) 替代常数。猜测波动下降的速度，再用解析式验证。
# 3. 设冲击间的共同相关系数为 0.1。尝试用 v.T @ Sigma @ v 计算方差。
#    这时，仅凭总量波动不消失，能否断定供应商高度集中？
