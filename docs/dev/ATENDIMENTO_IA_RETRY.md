# Fila de retry do Atendimento IA (`POST /v1/reply`)

## Comportamento

- Falha em `/v1/reply` com `timeout`, erro de conexão ou HTTP 5xx **não descarta**
  a mensagem: ela entra numa fila no Redis e o lead **não** recebe resposta do
  fluxo normal na hora (evita duas respostas quando o retry chegar).
- Falha de contrato (4xx, JSON inválido, `bubbles` ausente, `not_configured`)
  continua caindo no fallback antigo, sem retry.
- Antes de cada tentativa, o job consulta `GET /health`. Se a API não voltou,
  ele reagenda e não gasta os 45 s de timeout do `/v1/reply`.
- Backoff: 30 s → 60 s → 120 s → 300 s → 600 s → 1200 s → 1800 s (teto).
- TTL: 24 h contados da primeira falha. Depois disso a pendência é descartada,
  **sem reengajamento automático**.
- Se o mesmo `chat_id` mandou várias mensagens durante a queda, só a **mais
  recente** fica na fila; jobs das mensagens antigas saem com `superseded`.
- Se uma mensagem mais nova for respondida pelo caminho normal, a pendência
  antiga do chat é limpa.
- Bot desligado/pausado durante a queda não recebe resposta atrasada.

O payload do `/v1/reply` não mudou: mesmo `bot_id`, `chat_id` inteiro, `text`,
`first_name`, `username`, `reset`. A resposta também sai pelo mesmo render
(`deliver_reply`) do caminho normal, incluindo checkout/PIX quando a API pede.

## Onde está

- `internal_logic/services/atendimento_ia_retry.py` — fila, agendamento e job RQ.
- `internal_logic/services/atendimento_ia_flow.py` — enfileira na falha e
  limpa a pendência quando a resposta normal é entregue.
- `internal_logic/services/atendimento_ia_service.py` — `is_retryable_error()`.

## Operação

O job `internal_logic.services.atendimento_ia_retry.run_retry` roda na fila
**`marathon`**, que é a única com `--with-scheduler` em produção (unit
`rq-scheduler.service`). Se outra fila passar a ter scheduler, trocar
`REPLY_QUEUE_NAME`/`_schedule()`.

Chaves no Redis:

- `ai:retry:pending:<bot_id>` — hash `chat_id -> JSON` da pendência;
- `ai:retry:seq` — contador monotonicamente crescente;
- `rq:job:ai:retry:<bot>:<chat>:<seq>:<attempt>` — job agendado.

Resultados possíveis do job (visíveis em `job.result`): `sent`, `api_down`,
`retry`, `superseded`, `expired`, `dropped`, `gone`, `not_configured`,
`bot_off`, `render_failed`.

Inspeção rápida no container:

```
lxc exec grimbots -- bash -c 'cd /root/grimbots && ./venv/bin/python -c "
from internal_logic.services import atendimento_ia_retry as r
print(r._redis().hgetall(\"ai:retry:pending:<BOT>\"))
"'
```

Descartar manualmente uma pendência: `r.drop_pending(bot_id, chat_id)`.
O job agendado correspondente continua no Redis, mas ao rodar devolve `gone`.

Testes: `./venv/bin/python -m pytest tests/test_atendimento_ia_retry.py
tests/test_atendimento_ia_flow.py tests/test_atendimento_ia_service.py -q`
