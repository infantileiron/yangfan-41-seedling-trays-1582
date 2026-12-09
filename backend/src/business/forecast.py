from __future__ import annotations

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from .trays import matrix, split_trays

MODEL_PARAMS = dict(max_iter=110, max_leaf_nodes=11, min_samples_leaf=13,
                    learning_rate=.09, l2_regularization=.2, random_state=411129)


def fit_loss_model(source):
    """以每苗损耗率为目标、穴盘苗数为样本权重拟合直方图梯度提升模型。"""
    src_total = np.array([row["plants"] for row in source])
    src_loss = np.array([row["loss"] for row in source])
    model = HistGradientBoostingRegressor(**MODEL_PARAMS)
    model.fit(matrix(source), src_loss / src_total, sample_weight=src_total)
    return model


def predict_loss_counts(model, trays):
    """预测每盘损耗株数（损耗率裁剪到 [0,1] 后乘以待起株数）。"""
    rates = np.clip(model.predict(matrix(trays)), 0, 1)
    return rates * np.array([row["plants"] for row in trays])


def train(rows):
    source, holdout, pending = split_trays(rows)
    src_total = np.array([row["plants"] for row in source])
    src_loss = np.array([row["loss"] for row in source])
    model = fit_loss_model(source)

    def predict(trays):
        return predict_loss_counts(model, trays)

    observed = np.array([row["loss"] for row in holdout])
    residuals = observed - predict(holdout)
    margin = max(0, float(np.quantile(residuals, .8, method="higher")))
    baseline = (src_loss.sum() / src_total.sum()) * np.array([row["plants"] for row in holdout])
    return pending, predict(pending), margin, {
        "盲测损耗数量 MAE": float(np.abs(residuals).mean()),
        "按总率的盲测 MAE": float(np.abs(observed - baseline).mean()),
        "每盘残差缓冲（株）": margin,
    }
