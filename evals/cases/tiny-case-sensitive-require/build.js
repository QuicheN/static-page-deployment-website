const fs = require('fs');
const config = require('./Config');
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', '<h1>' + config.title + '</h1>');
