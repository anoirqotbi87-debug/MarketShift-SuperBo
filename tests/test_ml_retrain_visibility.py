"""Tests de non-régression pour le suivi single-flight et la visibilité du ré-entraînement ML."""

from unittest.mock import MagicMock, patch
from ml.trainer import MLTrainer


def test_force_retrain_single_flight_and_status():
    trainer = MLTrainer(connector=None)
    trainer._symbols = ["EURUSD", "BTCUSD"]

    mock_proc = MagicMock()
    mock_proc.pid = 4242
    mock_proc.poll.return_value = None  # processus actif

    with patch("subprocess.Popen", return_value=mock_proc) as popen_mock:
        first = trainer.force_retrain()
        assert first == "started"
        assert trainer.is_retraining is True
        assert trainer.last_train_status == "running"
        popen_mock.assert_called_once()

        # Second appel pendant que le worker tourne -> pas de doublon
        second = trainer.force_retrain()
        assert second == "already_running"
        popen_mock.assert_called_once()

    # Fin du worker
    mock_proc.poll.return_value = 0
    assert trainer.is_retraining is False


def test_force_retrain_without_symbols_returns_unavailable():
    trainer = MLTrainer(connector=None)
    trainer._symbols = []
    assert trainer.force_retrain() == "unavailable"
    assert trainer.is_retraining is False
