import {
  apiUrl,
  getApiBaseUrl,
  getApiDisplayOrigin,
  getRuntimeAuth0Config,
  isBackendApiRequest,
} from './api';

describe('API base URL and proxy resolution', () => {
  const origEnv = { ...process.env };
  const origLocation = window.location;

  const setMockLocation = (hostname: string, origin: string) => {
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: {
        ...origLocation,
        hostname,
        origin,
      },
    });
  };

  afterEach(() => {
    process.env = { ...origEnv };
    delete window.__TESSERAK_CONFIG__;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: origLocation,
    });
  });

  test('defaults to http://localhost:8000 on localhost when REACT_APP_API_URL is unset', () => {
    delete process.env.REACT_APP_API_URL;
    setMockLocation('localhost', 'http://localhost:3000');

    expect(getApiBaseUrl()).toBe('http://localhost:8000');
    expect(apiUrl('/api/auth/status')).toBe('http://localhost:8000/api/auth/status');
    expect(apiUrl('clusters')).toBe('http://localhost:8000/clusters');
    expect(isBackendApiRequest('http://localhost:8000/api/overview')).toBe(true);
    expect(isBackendApiRequest('http://localhost:8000/api/auth/email/login')).toBe(false);
    expect(isBackendApiRequest('https://tesserak.us.auth0.com/userinfo')).toBe(false);
  });

  test('uses same-origin relative URLs automatically on VS Code DevTunnels or remote origins', () => {
    delete process.env.REACT_APP_API_URL;
    setMockLocation('vjlqwwj3-3000.inc1.devtunnels.ms', 'https://vjlqwwj3-3000.inc1.devtunnels.ms');

    expect(getApiBaseUrl()).toBe('');
    expect(apiUrl('/api/auth/email/register')).toBe('/api/auth/email/register');
    expect(apiUrl('/clusters?refresh=true')).toBe('/clusters?refresh=true');
    expect(getApiDisplayOrigin()).toBe('https://vjlqwwj3-3000.inc1.devtunnels.ms');
    expect(isBackendApiRequest('/api/profile')).toBe(true);
    expect(isBackendApiRequest('https://vjlqwwj3-3000.inc1.devtunnels.ms/api/profile')).toBe(true);
    expect(isBackendApiRequest('https://vjlqwwj3-3000.inc1.devtunnels.ms/clusters')).toBe(true);
    expect(isBackendApiRequest('/api/auth/email/register')).toBe(false);
  });

  test('honors explicit REACT_APP_API_URL and strips trailing slashes', () => {
    process.env.REACT_APP_API_URL = 'https://vjlqwwj3-8000.inc1.devtunnels.ms///';
    setMockLocation('vjlqwwj3-3000.inc1.devtunnels.ms', 'https://vjlqwwj3-3000.inc1.devtunnels.ms');

    expect(getApiBaseUrl()).toBe('https://vjlqwwj3-8000.inc1.devtunnels.ms');
    expect(apiUrl('/api/overview')).toBe('https://vjlqwwj3-8000.inc1.devtunnels.ms/api/overview');
    expect(isBackendApiRequest('https://vjlqwwj3-8000.inc1.devtunnels.ms/clusters')).toBe(true);
    expect(isBackendApiRequest('https://vjlqwwj3-8000.inc1.devtunnels.ms/api/auth/status')).toBe(false);
  });

  test('supports "/" REACT_APP_API_URL and runtime window.__TESSERAK_CONFIG__ override', () => {
    process.env.REACT_APP_API_URL = '/';
    setMockLocation('localhost', 'http://localhost:3000');
    expect(getApiBaseUrl()).toBe('');
    expect(apiUrl('/api/pipelines')).toBe('/api/pipelines');

    window.__TESSERAK_CONFIG__ = { API_URL: 'https://api.tesserak.internal/' };
    expect(getApiBaseUrl()).toBe('https://api.tesserak.internal');
    expect(apiUrl('/clusters')).toBe('https://api.tesserak.internal/clusters');
  });

  test('prefers empty string window.__TESSERAK_CONFIG__.API_URL over REACT_APP_API_URL for same-origin proxy', () => {
    process.env.REACT_APP_API_URL = 'http://localhost:8000';
    setMockLocation('localhost', 'http://localhost:3000');
    window.__TESSERAK_CONFIG__ = { API_URL: '' };

    expect(getApiBaseUrl()).toBe('');
    expect(apiUrl('/api/auth/status')).toBe('/api/auth/status');
    expect(isBackendApiRequest('/api/clusters')).toBe(true);
    expect(isBackendApiRequest('http://localhost:8000/api/clusters')).toBe(false);
  });

  test('resolves Auth0 config from window.__TESSERAK_CONFIG__ first and falls back to REACT_APP_AUTH0_*', () => {
    delete process.env.REACT_APP_AUTH0_DOMAIN;
    delete process.env.REACT_APP_AUTH0_CLIENT_ID;
    delete process.env.REACT_APP_AUTH0_AUDIENCE;
    delete window.__TESSERAK_CONFIG__;

    expect(getRuntimeAuth0Config()).toEqual({
      domain: '',
      clientId: '',
      audience: '',
      isConfigured: false,
    });

    process.env.REACT_APP_AUTH0_DOMAIN = ' build-time.us.auth0.com ';
    process.env.REACT_APP_AUTH0_CLIENT_ID = ' build-client-123 ';
    process.env.REACT_APP_AUTH0_AUDIENCE = ' https://build.api.tesserak.dev ';
    window.__TESSERAK_CONFIG__ = {
      API_URL: '',
      AUTH0_DOMAIN: '',
      AUTH0_CLIENT_ID: '',
      AUTH0_AUDIENCE: '',
    };

    expect(getRuntimeAuth0Config()).toEqual({
      domain: 'build-time.us.auth0.com',
      clientId: 'build-client-123',
      audience: 'https://build.api.tesserak.dev',
      isConfigured: true,
    });

    window.__TESSERAK_CONFIG__ = {
      AUTH0_DOMAIN: ' runtime.us.auth0.com ',
      AUTH0_CLIENT_ID: ' runtime-client-456 ',
      AUTH0_AUDIENCE: ' https://runtime.api.tesserak.dev ',
    };

    expect(getRuntimeAuth0Config()).toEqual({
      domain: 'runtime.us.auth0.com',
      clientId: 'runtime-client-456',
      audience: 'https://runtime.api.tesserak.dev',
      isConfigured: true,
    });
  });

  test('marks placeholder Auth0 values as unconfigured', () => {
    delete process.env.REACT_APP_AUTH0_DOMAIN;
    delete process.env.REACT_APP_AUTH0_CLIENT_ID;
    window.__TESSERAK_CONFIG__ = {
      AUTH0_DOMAIN: 'your-tenant.us.auth0.com',
      AUTH0_CLIENT_ID: 'your-auth0-client-id',
    };

    expect(getRuntimeAuth0Config().isConfigured).toBe(false);
  });
});
