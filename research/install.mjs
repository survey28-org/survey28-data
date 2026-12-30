// Run manually from the data checkout. launchd cannot rely on a shell's PATH
// or access to Desktop; install just the analyst runtime, never a data checkout.
import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

if (process.platform !== 'darwin') throw new Error('The local scheduler uses macOS launchd');
process.umask(0o077);
const label = 'org.survey28.research';
const domain = `gui/${process.getuid()}`;
const root = join(homedir(), 'Library/Application Support/Survey28/Research');
const app = join(root, 'app');
const agents = join(homedir(), 'Library/LaunchAgents');
const plist = join(agents, `${label}.plist`);
const key = join(root, 'claim.key');
const omp = execFileSync('/usr/bin/which', ['omp'], { encoding: 'utf8' }).trim();
mkdirSync(app, { recursive: true });
mkdirSync(agents, { recursive: true });
if (!existsSync(key)) writeFileSync(key, randomBytes(32).toString('hex'), { flag: 'wx' });
execFileSync('node_modules/.bin/wrangler', ['secret', 'put', 'RESEARCH_KEY', '-c', 'research/wrangler.jsonc'],
  { input: readFileSync(key), stdio: ['pipe', 'inherit', 'inherit'] });

for (const name of ['review.mjs', 'director.md', 'registry.mjs', 'ckan.mjs', 'doi.mjs', 'screens.mjs']) {
  copyFileSync(new URL(name, import.meta.url), join(app, name));
}
const config = {
  Label: label, RunAtLoad: true, StartInterval: 900, ProcessType: 'Background',
  ProgramArguments: [process.execPath, join(app, 'review.mjs')], WorkingDirectory: root,
  EnvironmentVariables: { PATH: `${dirname(omp)}:${dirname(process.execPath)}:/opt/homebrew/bin:/usr/bin:/bin` },
  StandardOutPath: join(root, 'reviews.log'), StandardErrorPath: join(root, 'reviews.log'),
};
execFileSync('plutil', ['-convert', 'xml1', '-o', plist, '-'], { input: JSON.stringify(config) });
const loaded = execFileSync('launchctl', ['list'], { encoding: 'utf8' }).split('\n').some(s => s.endsWith(`\t${label}`));
if (loaded) execFileSync('launchctl', ['bootout', `${domain}/${label}`]);
execFileSync('launchctl', ['bootstrap', domain, plist]);
console.log(`Installed ${label}. Log: ${config.StandardOutPath}`);
