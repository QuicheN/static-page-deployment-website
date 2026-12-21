// This import does not exist: the build must fail with a clear "could not resolve" error.
import { missing } from './does-not-exist.js'

document.querySelector('#app').textContent = missing()
