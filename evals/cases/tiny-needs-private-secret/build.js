const fs = require('fs');
const key = process.env.STRIPE_SECRET_KEY;
if (!key) {
  console.error('Error: STRIPE_SECRET_KEY is required to fetch the product list');
  process.exit(1);
}
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', '<h1>Products</h1>');
