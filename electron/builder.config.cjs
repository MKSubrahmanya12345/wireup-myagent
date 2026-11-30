'use strict'
/**
 * electron-builder config for wireup-mcp.
 *
 * The SPA is served by the loopback HTTP server in electron/main.cjs, so the
 * built frontend ships as a resource next to app.asar. No node-pty/native
 * modules are used here, so there is nothing to unpack or rebuild.
 */

const ARCHS = ['x64', 'arm64']

module.exports = {
  appId: 'space.wireup.mcp',
  productName: 'WireUp MCP',
  copyright: 'WireUp',
  directories: {
    output: 'release',
  },
  files: [
    'electron/**/*',
    'package.json',
  ],
  extraResources: [
    { from: 'frontend/dist', to: 'app/frontend/dist' },
    { from: 'frontend/public/wireup-logo.png', to: 'app/frontend/public/wireup-logo.png' },
    // Browser dev's ESP Wi-Fi bridge plugin runs this worker from the repo.
    // Ship it so the packaged loopback server can start the same bridge.
    { from: 'frontend/scripts', to: 'app/frontend/scripts', filter: ['*.py'] },
    // Backend ComponentCatalog's historical default path; without it a bare
    // dist backend cannot load its starter templates at import time.
    {
      from: 'vendor/velxio/frontend/public/components-metadata.json',
      to: 'app/vendor/velxio/frontend/public/components-metadata.json',
    },
    // Lets the packaged binary host the installer renderer via --installer.
    {
      from: 'installer',
      to: 'app/installer',
      filter: ['**/*', '!builder.win.config.cjs', '!install.sh', '!package.json'],
    },
    // A bare dist can then start the backend directly (the installer layout is
    // still preferred). Keep tests/local generated data out of the payload.
    {
      from: 'backend',
      to: 'app/backend',
      filter: ['**/*', '!tests/**', '!data/**', '!**/__pycache__/**'],
    },
    // The local LangGraph agent runs beside the backend. Ship its source so
    // the packaged app starts it without a checkout or a second install.
    {
      from: 'langgraph-agent',
      to: 'app/langgraph-agent',
      filter: ['lgraph_agent/**/*', 'requirements.txt', '!**/__pycache__/**', '!data/**', '!.env'],
    },
  ],
  asar: true,
  npmRebuild: false,
  buildDependenciesFromSource: false,
  mac: {
    category: 'public.app-category.developer-tools',
    target: [
      { target: 'dmg', arch: ARCHS },
      { target: 'zip', arch: ARCHS },
    ],
    hardenedRuntime: true,
    gatekeeperAssess: false,
    identity: process.env.CSC_LINK ? undefined : null,
  },
  dmg: {
    title: 'WireUp MCP',
    contents: [
      { x: 140, y: 200, type: 'file' },
      { x: 400, y: 200, type: 'link', path: '/Applications' },
    ],
  },
  win: {
    executableName: 'wireup-mcp',
    target: [{ target: 'nsis', arch: ARCHS }],
  },
  nsis: {
    oneClick: false,
    perMachine: false,
    allowToChangeInstallationDirectory: true,
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: 'WireUp MCP',
    deleteAppDataOnUninstall: false,
  },
  linux: {
    executableName: 'wireup-mcp',
    target: [
      { target: 'AppImage', arch: ARCHS },
      { target: 'deb', arch: ARCHS },
      { target: 'tar.gz', arch: ARCHS },
    ],
    category: 'Development',
    maintainer: 'WireUp',
    synopsis: 'WireUp MCP 2D hardware simulator',
  },
  publish: null,
  extraMetadata: {
    main: 'electron/main.cjs',
  },
  artifactName: '${productName}-${version}-${os}-${arch}.${ext}',
}
