require('@testing-library/jest-dom');
const whatwgFetch = require('whatwg-fetch');
const { TextEncoder, TextDecoder } = require('util');

const fetchApi = whatwgFetch.fetch || whatwgFetch;

global.fetch = fetchApi;
global.Headers = whatwgFetch.Headers;
global.Request = whatwgFetch.Request;
global.Response = whatwgFetch.Response;
global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

global.localStorage = {
  _data: new Map(),
  clear() {
    this._data.clear();
  },
  getItem(key) {
    return this._data.has(key) ? this._data.get(key) : null;
  },
  setItem(key, value) {
    this._data.set(key, String(value));
  },
  removeItem(key) {
    this._data.delete(key);
  }
};
