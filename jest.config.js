module.exports = {
  testEnvironment: 'jsdom',
  roots: ['<rootDir>/frontend'],
  setupFilesAfterEnv: ['<rootDir>/frontend/jest.setup.js'],
  moduleNameMapper: {
    '\\.(css|less|scss|sass)$': 'identity-obj-proxy'
  },
  testMatch: ['**/__tests__/**/*.test.js'],
  collectCoverageFrom: ['txwtf/static/js/**/*.js'],
  coverageDirectory: 'frontend/coverage'
};
