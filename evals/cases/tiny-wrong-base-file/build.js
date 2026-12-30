const fs = require('fs');
const base = fs.readFileSync('base.txt', 'utf8').trim();
if (base !== '/') {
  console.error('Error: cannot resolve asset base "' + base + '"');
  process.exit(1);
}
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', '<h1>built with base ' + base + '</h1>');
