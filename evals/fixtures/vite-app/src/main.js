import { greeting } from './greeting.js'
import './style.css'

document.querySelector('#app').innerHTML = `<h1>${greeting(import.meta.env.VITE_SITE_NAME)}</h1>`

let count = 0
const button = document.querySelector('#counter')
button.addEventListener('click', () => {
  count += 1
  button.textContent = `Clicked ${count} times`
})
