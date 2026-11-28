import { cp, mkdir, writeFile } from 'node:fs/promises';
const api = (process.env.VITE_API_BASE || '/api').replace(/\/$/, '');
if (api !== '/api' && !/^https:\/\//.test(api)) throw new Error('Use /api or an HTTPS API URL');
await mkdir('dist', { recursive: true });
await cp('web', 'dist', { recursive: true });
await cp('index.html', 'dist/index.html');
await writeFile('dist/config.js', 'export const API = ' + JSON.stringify(api) + ';\n');
