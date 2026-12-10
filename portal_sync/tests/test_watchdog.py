from portal_sync.watchdog import Watchdog


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make(token="xoxb-test"):
    clock, sent = Clock(), []
    wd = Watchdog(token, "#monitor-sites", 15 * 60, clock=clock,
                  send=lambda t, c, text: sent.append((c, text)))
    return wd, clock, sent


def test_sem_alerta_antes_de_15_min():
    wd, clock, sent = make()
    clock.now += 14 * 60
    wd.check()
    assert sent == []


def test_alerta_uma_vez_e_avisa_quando_volta():
    wd, clock, sent = make()
    wd.cycle_ok()
    clock.now += 16 * 60
    wd.check()
    wd.check()
    assert len(sent) == 1
    assert sent[0][0] == "#monitor-sites"
    assert "16 min" in sent[0][1] and "último ciclo ok" in sent[0][1]

    wd.cycle_ok()
    assert len(sent) == 2 and "voltou" in sent[1][1]

    # nova queda alerta de novo
    clock.now += 15 * 60
    wd.check()
    assert len(sent) == 3


def test_ciclo_ok_sem_queda_nao_manda_nada():
    wd, clock, sent = make()
    clock.now += 10 * 60
    wd.cycle_ok()
    clock.now += 10 * 60
    wd.check()
    assert sent == []


def test_nunca_teve_ciclo_ok():
    wd, clock, sent = make()
    clock.now += 15 * 60
    wd.check()
    assert "nenhum ciclo ok desde a subida" in sent[0][1]


def test_falha_no_slack_nao_propaga():
    clock = Clock()

    def boom(*_):
        raise RuntimeError("fora do ar")

    wd = Watchdog("x", "#c", 60, clock=clock, send=boom)
    clock.now += 61
    wd.check()  # não levanta


def test_sem_token_nao_envia():
    wd, clock, sent = make(token=None)
    clock.now += 16 * 60
    wd.check()
    assert sent == []


def test_restart_no_meio_da_queda_avisa_quando_volta():
    wd, clock, sent = make()
    wd.resume(clock.now - 60 * 60)  # último ok 1 h antes da subida
    clock.now += 20 * 60
    wd.check()
    assert sent == []  # a instância anterior já alertou
    wd.cycle_ok()
    assert len(sent) == 1 and "voltou" in sent[0][1]
    assert "estava sem ciclo ok desde" in sent[0][1]


def test_restart_sem_queda_conta_do_ultimo_ok():
    wd, clock, sent = make()
    wd.resume(clock.now - 5 * 60)
    wd.cycle_ok()
    assert sent == []
    clock.now += 16 * 60
    wd.check()
    assert len(sent) == 1 and "último ciclo ok" in sent[0][1]


def test_restart_sem_log_conta_da_subida():
    wd, clock, sent = make()
    wd.resume(None)
    clock.now += 15 * 60
    wd.check()
    assert "nenhum ciclo ok desde a subida" in sent[0][1]


def test_voltou_diz_desde_quando():
    wd, clock, sent = make()
    wd.cycle_ok()
    clock.now += 16 * 60
    wd.check()
    wd.cycle_ok()
    assert "estava sem ciclo ok desde" in sent[1][1]
