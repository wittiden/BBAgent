import { defineConfig } from '@playwright/test';
const bffPort = Number(process.env.BBAGENT_TEST_BFF_PORT || '8000');
export default defineConfig({
  testDir: './e2e',
  use: { baseURL: 'http://127.0.0.1:5173', channel: process.env.BBAGENT_TEST_BROWSER },
  webServer: [
    { command: `uv run --frozen python -m uvicorn backend.app:app --port ${bffPort}`, port: bffPort, env: { BBAGENT_DB_URL: 'memory://' } },
    { command: 'npm run dev', port: 5173, env: { BBAGENT_BFF_URL: `http://127.0.0.1:${bffPort}` } }
  ]
});
