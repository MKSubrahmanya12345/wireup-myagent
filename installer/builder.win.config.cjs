'use strict'
/**
 * electron-builder config for the portable Windows installer UI.
 *
 * The installer app is packaged as win-unpacked. The full WireUp payload is
 * copied into resources/payload before this build, so the installer can copy
 * everything into the folders the user chooses.
 */

const VERSION = require('../package.json').version
const PAYLOAD = process.env.WIREUP_WIN_PAYLOAD || 'build/windows-installer/stage/payload'

module.exports = {
  appId: 'space.wireup.installer',
  productName: 'WireUp Installer',
  copyright: 'WireUp',
  directories: {
    app: 'installer',
    output: 'release/installer-windows',
  },
  files: [
    'main.cjs',
    'preload.cjs',
    'installer.cjs',
    'installer-ipc.cjs',
    'index.html',
    'styles.css',
    'renderer.js',
    'assets/**/*',
    'package.json',
  ],
  extraResources: [
    { from: PAYLOAD, to: 'payload' },
  ],
  asar: true,
  npmRebuild: false,
  buildDependenciesFromSource: false,
  win: {
    executableName: 'WireUp Installer',
    target: [{ target: 'dir', arch: ['x64'] }],
  },
  publish: null,
  extraMetadata: {
    version: VERSION,
    main: 'main.cjs',
  },
  artifactName: '${productName}-${version}-${os}-${arch}.${ext}',
}
