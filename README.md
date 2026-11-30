# NoticiasIA

Sistema modular em Python para rodar **100% na nuvem via GitHub Actions**, responsável por coletar diariamente as principais notícias de Inteligência Artificial via feeds RSS públicos, selecionar e roteirizar cada uma com Gemini, convertê-las em áudio de voz compatível com WhatsApp (OGG Opus mono) e enviá-las uma por uma via **Green-API**.

**Regra central do pipeline:** `1 notícia = 1 item estruturado = 1 áudio separado no WhatsApp`.

---

## Arquitetura do Projeto

```text
./
├── main.py                      # Orquestrador CLI (--limit, --dry-run)
├── requirements.txt             # Dependências Python
├── .env.example                 # Modelo de variáveis de ambiente
├── .gitignore                   # Arquivos ignorados (.env, .venv, temp_audio/, etc.)
├── README.md                    # Documentação do projeto
├── data/
│   └── historico.json           # Memória persistente de notícias já enviadas
├── core/
│   ├── __init__.py
│   ├── news_curator.py          # Curadoria em 2 etapas (Feeds RSS públicos + Gemini response_schema)
│   ├── audio_generator.py       # Síntese TTS com edge-tts e conversão OGG Opus via FFmpeg
│   └── whatsapp_client.py       # Envio sequencial via Green-API (sendFileByUpload)
├── utils/
│   ├── __init__.py
│   ├── config.py                # Carregamento e validação de variáveis (.env / Secrets)
│   └── history_manager.py       # Leitura, deduplicação e atualização do historico.json
└── .github/
    └── workflows/
        └── daily_news.yml       # Agendamento diário às 21h BRT (00:00 UTC) + disparo manual
```

---

## Como o Pipeline Funciona

1. **Carregamento de histórico (`utils/history_manager.py`):** Lê `data/historico.json` para evitar repetir notícias já enviadas anteriormente.
2. **Curadoria em 2 etapas (`core/news_curator.py`):**
   - **Etapa 1 (Coleta RSS + enriquecimento opcional):** Lê feeds RSS/Atom públicos confiáveis de IA e tecnologia (Google News PT-BR, TechCrunch AI, The Verge AI, Ars Technica, MIT Technology Review AI e OpenAI News) com timeout curto por fonte e fallback automático de 24h para 48h. Quando possível, extrai o texto principal da página da notícia via `html.parser` (timeout de 5s, limite de ~3.000 caracteres), ignorando silenciosamente bloqueios ou timeouts.
   - **Etapa 2 (Briefing estruturado em 4 partes com Gemini):** Envia os dados inéditos para o `gemini-3.6-flash` com **Pydantic** (`response_schema=ListaNoticiasLLM`) e monta o roteiro em Python sempre nesta ordem fixa (~220 a 340 palavras, cerca de 1m30s a 2m30s por áudio):
     1. **Nome da notícia** (título + fonte anunciados de forma fluida)
     2. **O que aconteceu** (fatos concretos, números e contexto, sem inventar dados)
     3. **Análise profunda** (contexto técnico/estratégico, comparação de mercado e limitações)
     4. **Impacto** (consequências práticas para desenvolvedores, empresas e usuários)
3. **Síntese e conversão de áudio (`core/audio_generator.py`):**
   - Gera o áudio inicial com `edge-tts` (padrão `pt-BR-AntonioNeural`) em `temp_audio/`.
   - Converte com `FFmpeg` para OGG Opus mono (`-c:a libopus -b:a 32k -ac 1`).
4. **Envio pareado no WhatsApp — áudio + texto (`core/whatsapp_client.py`):**
   - Para cada notícia:
     1. Envia primeiro o arquivo `.ogg` via `POST {GREEN_MEDIA_URL}/waInstance{GREEN_ID_INSTANCE}/sendFileByUpload/{GREEN_API_TOKEN}` e valida HTTP `200` + `idMessage` antes de registrar no `data/historico.json`.
     2. Aguarda **2 segundos** para manter a ordenação correta no chat.
     3. Envia em seguida o texto formatado (`*Título*`, `_Fonte_`, `*O que aconteceu:*`, `*Análise profunda:*`, `*Impacto prático:*`) via `POST {GREEN_API_URL}/waInstance{GREEN_ID_INSTANCE}/sendMessage/{GREEN_API_TOKEN}`.
     4. Remove o arquivo temporário `.ogg` e aguarda **4 segundos** antes de iniciar a próxima notícia.

---

## Pré-requisitos Locais

- **Python 3.11+**
- **FFmpeg** instalado e disponível no `PATH` do sistema
- Conta/chave da **Google Gemini API** (compatível com o plano gratuito usando feeds RSS)
- Instância ativa na **Green-API** para WhatsApp

---

## Setup Local

1. **Crie e ative o ambiente virtual:**

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

   *(No Linux/macOS: `python3 -m venv .venv && source .venv/bin/activate`)*

2. **Instale as dependências:**

   ```bash
   pip install -r requirements.txt
   ```

3. **Configure as variáveis de ambiente:**

   Copie `.env.example` para `.env` (se ainda não existir) e preencha suas chaves reais:

   ```env
   GEMINI_API_KEY=sua_chave_gemini
   GEMINI_MODEL=gemini-3.6-flash
   TTS_VOICE=pt-BR-AntonioNeural
   GREEN_API_URL=https://7103.api.greenapi.com
   GREEN_MEDIA_URL=https://7103.media.greenapi.com
   GREEN_ID_INSTANCE=seu_id_instancia
   GREEN_API_TOKEN=seu_token_green_api
   WHATSAPP_CHAT_ID=5511999999999@c.us
   ```

   > Dica: Para grupos no WhatsApp, o `WHATSAPP_CHAT_ID` costuma terminar com `@g.us`; para contatos individuais, com `@c.us`.

---

## Uso via CLI

- **Simulação local sem enviar no WhatsApp (`--dry-run`):**

  Gera os roteiros e salva os áudios `.ogg` em `temp_audio/` para inspeção local, sem disparar mensagens e sem alterar `data/historico.json`:

  ```bash
  python main.py --limit 2 --dry-run
  ```

- **Teste real limitado (`--limit N`):**

  Envia no máximo `N` notícias/áudios para o WhatsApp configurado:

  ```bash
  python main.py --limit 2
  ```

- **Execução padrão (diária):**

  ```bash
  python main.py
  ```

---

## Deploy Automático no GitHub Actions

O workflow [`.github/workflows/daily_news.yml`](.github/workflows/daily_news.yml) executa automaticamente todos os dias às **21:00 BRT** (`cron: '0 0 * * *'` em UTC) e também permite disparo manual via **workflow_dispatch**.

### Passo a passo no GitHub

1. Envie o repositório para o GitHub (certificando-se de que o `.env` **não** seja commitado).
2. No repositório, acesse **Settings → Secrets and variables → Actions → New repository secret** e cadastre:

   | Secret | Obrigatório | Descrição |
   | --- | --- | --- |
   | `GEMINI_API_KEY` | Sim | Chave da API do Google Gemini |
   | `GEMINI_MODEL` | Opcional | Modelo Gemini (padrão: `gemini-3.6-flash`) |
   | `TTS_VOICE` | Opcional | Voz do edge-tts (padrão: `pt-BR-AntonioNeural`) |
   | `GREEN_API_URL` | Opcional | URL base da API Green-API para textos (fallback automático para `GREEN_MEDIA_URL`) |
   | `GREEN_MEDIA_URL` | Sim | URL base de mídia da instância Green-API |
   | `GREEN_ID_INSTANCE` | Sim | ID da instância na Green-API |
   | `GREEN_API_TOKEN` | Sim | Token da instância na Green-API |
   | `WHATSAPP_CHAT_ID` | Sim | Destinatário (`55DDDNUMERO@c.us` ou grupo `@g.us`) |

3. Em **Actions**, habilite os workflows se necessário e teste manualmente clicando em **NoticiasIA Daily Dispatch → Run workflow**.
4. Ao final de cada execução, o próprio workflow faz commit e push automático de `data/historico.json` usando `permissions: contents: write`.
