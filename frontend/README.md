# 360SUS frontend

## Requisitos

- Node.js 20.9+ ou 22 LTS e npm.
- API 360SUS disponível localmente em `http://127.0.0.1:8000` (padrão).
- Para ver geometrias, backend com PostGIS e ao menos uma versão geográfica aprovada. Indicadores exigem release aprovado compatível.

## Executar

```bash
cd frontend
npm install
npm run dev
```

Abra `http://127.0.0.1:3000`. Antes disso, inicie o backend conforme `docs/runbooks/development.md`. A aplicação usa um rewrite same-origin de `/api/backend/*` para o backend local, então não requer CORS nem credenciais no navegador. Para outra URL local, defina `SUS360_BACKEND_URL` ao iniciar Next.js.

Verificações:

```bash
npm test
npm run lint
npm run build
```

## Comportamento dos dados

A lista de geographies orienta a navegação independente de release. A edição do release é respeitada para perfil e mapa temático. Estado carrega apenas as geometrias municipais daquele estado, sob demanda. O indicador M2.5 é um escopo de piloto municipal para Goiânia e Uberlândia; geometrias fora desse par aparecem neutras. Uma cor neutra representa célula sem observação disponível e nunca é interpretada como zero.

## M3.3 — perfis territoriais

O botão **Perfil territorial** alterna entre mapa e perfil sem desmontar o MapLibre. URLs preservam a seleção: `/?view=profile`, `/?state=31&view=profile` e `/?state=52&municipality=5208707&view=profile`. Voltar/avançar do navegador restaura o estado da rota. Indicadores e categorias vêm do catálogo aprovado; séries são carregadas ao expandir cada cartão e incluem uma tabela acessível.

O backend atual publica perfis anuais apenas para o escopo municipal piloto e não associa fontes a indicadores individuais. Para Brasil/estados a interface declara a falta de agregações e não soma municípios. Consulte [arquitetura M3.3](../docs/frontend-m3.3-architecture.md).
