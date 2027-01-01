# Srezix

**Have an idea? Get a real project to start from.**

Describe an app in plain English. Srezix writes it, runs it, tries to repair
what breaks, and tells you what passed and what failed. Then you download the
code.

**[Try it at srezix.vercel.app](https://srezix.vercel.app)**

[![Srezix: describe an app in plain English, get a project that has been run and checked](frontend/public/og-card.png)](https://srezix.vercel.app)

## What you get

- The full source code, as a ZIP with a clear folder structure
- A README and a setup guide for your project
- A report of every check: what passed, what failed, and what was not checked
- Later versions: ask for a change, or a repair, and keep the earlier version

It is a starting point, not a finished product. Not every build works, and the
ones that do not are marked that way.

To use the live site you need an account and your own
[Groq API key](https://console.groq.com), which has a free tier.

## How it works

A build goes through a pipeline of AI agents and checks:

1. **Understand** the request: what kind of app it is and what it must do
2. **Plan** the work and **design** the files
3. **Write** the backend and the frontend
4. **Debug**: run the files and fix what breaks
5. **Review** the code and **test** it
6. **Verify and repair**: start the finished app, check it, and try to fix what
   the checks found
7. **Document** it: the README, the setup guide and the report

Generated code never runs on the server itself. Each build runs in its own
Docker container, and the live site adds [gVisor](https://gvisor.dev) as a
second layer of isolation.

## Built with

| Part | Tools |
|---|---|
| API and pipeline | Python 3.11, FastAPI, SQLAlchemy, Alembic, SQLite |
| Website | React 19, TypeScript, Vite, TanStack Query |
| AI models | Groq |
| Running generated code | Docker, gVisor |
| Hosting | Vercel (website), a Linux server with Caddy (API) |

## Run it on your computer

You need Python 3.11, Node.js, Docker (running) and a Groq API key.

```bash
git clone https://github.com/Srezuhara/Srezix.git
cd Srezix

# API (http://localhost:8000)
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # Windows: copy .env.example .env
python start_server.py

# Website (http://localhost:5173), in a second terminal
cd frontend
npm install
npm run dev
```

[setup.md](setup.md) has the details: creating the admin account, the settings,
running the tests, and fixes for common problems.

## Where things are

| Folder | What is in it |
|---|---|
| `agents/` | The AI agents and the pipeline that runs them |
| `api_platform/` | The API: accounts, builds, downloads, the gallery |
| `tools/` | The sandbox, the checks and the automatic repairs |
| `prompts/` | What the agents are told |
| `frontend/` | The website |
| `templates/`, `docker/` | The React starter and the container images |
| `docs/` | Deploying and running a server |

## Security

Please report security problems privately. [SECURITY.md](SECURITY.md) says how.

## Contributing

Bug reports and ideas are welcome in
[Issues](https://github.com/Srezuhara/Srezix/issues).

## License

[MIT](LICENSE)
