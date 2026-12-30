const fs = require('fs');
const title = process.env.VITE_SITE_TITLE;
if (!title) {
  console.error('Error: VITE_SITE_TITLE is not set');
  process.exit(1);
}
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', '<h1>' + title + '</h1>');
