const fs = require('fs');
fs.mkdirSync('public', { recursive: true });
fs.writeFileSync('public/index.html', fs.readFileSync('src/index.html', 'utf8'));
