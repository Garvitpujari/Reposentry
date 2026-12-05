# RepoSentry frontend

The frontend is a Vite + React development app for the RepoSentry FastAPI backend. It connects a GitHub repository, lists its open pull requests, starts and displays analyses, and downloads generated patches.

## Run locally

1. Configure the backend by copying `backend/.env.example` to `backend/.env` and setting `GROQ_API_KEY`. The default `GROQ_MODEL` is `openai/gpt-oss-120b`; set it to a model available to your Groq API key if needed. `GITHUB_TOKEN` is optional for public repositories. `E2B_API_KEY` is optional, but required to verify generated patches in an isolated sandbox. Without it, analysis can still produce patch files, but regression tests are not run and patches are marked unverified.
2. In a terminal, start the backend from the `backend` directory:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   uvicorn app.main:app --reload
   ```

3. In a second terminal, start the frontend from the `frontend` directory:

   ```powershell
   npm install
   npm run dev
   ```

4. Open the Vite URL (by default `http://127.0.0.1:5173`). The frontend proxies `/api` requests to `http://127.0.0.1:8000`.

To use a different backend, set `VITE_API_URL` before starting/building the frontend, for example `$env:VITE_API_URL="http://127.0.0.1:8000"`. The backend must allow the frontend origin in `CORS_ORIGINS` when the proxy is not used.

## Connected smoke test

- Check the header/backend status says **API connected**.
- Connect a public GitHub repository with `owner/repository` or its GitHub URL.
- Select a pull request, then choose **Review**.
- Inspect the analysis, findings, verification output, and generated regression tests. If the analysis includes a patch, download it; it is marked verified only when isolated tests pass.

The frontend production bundle can be checked with `npm run build`.
