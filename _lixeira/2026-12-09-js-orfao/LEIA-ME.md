# JS órfão removido de static/js (09/dez/2026)

Nenhum destes arquivos era referenciado por template, rota Python ou pelo
service worker (`static/sw.js`). Foram movidos com `git mv`, então o
histórico completo continua no git — nada foi apagado.

| Arquivo | Linhas | Por que saiu |
|---|---|---|
| flow_editor.js | 5441 | `templates/flow_editor.html` carrega `drawflow/drawflow.min.js` + `drawflowAdapter.js` e dois blocos inline; este arquivo não é usado |
| flow_editor_v∞.js | 792 | variante do editor, sem referência |
| flow_editor_react.js | 768 | variante React, sem referência |
| FLOW_ENGINE_V8.js | 541 | engine antiga, sem referência |
| FLOW_ENGINE_ROUTER_V8.js | 354 | router antigo, sem referência |
| TRADITIONAL_ENGINE_V8.js | 184 | engine tradicional antiga, sem referência |
| grim_flow_bridge.js | 377 | ponte do editor antigo, sem referência |
| meta_pixel_cookie_capture.js | 60 | não é carregado por nenhum template |

Para voltar um arquivo: `git mv _lixeira/2026-12-09-js-orfao/<arquivo> static/js/<arquivo>`
ou `git checkout <commit-anterior> -- static/js/<arquivo>`.

Ficaram em `static/js/`: `dashboard.js` (precache em sw.js), `drawflowAdapter.js`
(editor de fluxo atual), `friendly-errors.js`, `gamification.js`, `ui-components.js`.
