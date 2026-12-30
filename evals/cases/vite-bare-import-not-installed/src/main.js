import { sortBy } from 'lodash';

document.querySelector('#app').innerHTML = `<h1>${sortBy([3, 1, 2]).join(',')}</h1>`;
