const path = require('path')
const { pathToFileURL } = require('url')

function rendererUrl({ isPackaged, dev, appPath }, route) {
  if (!isPackaged && dev === '1') return `http://127.0.0.1:5173/#/${route}`
  return pathToFileURL(path.join(appPath, 'dist', 'index.html')).href + '#/' + route
}

function getPythonExecutable({ isPackaged, resourceRoot }) {
  return isPackaged
    ? path.join(resourceRoot, 'python', 'python.exe')
    : path.join(resourceRoot, '.venv', 'Scripts', 'python.exe')
}

function getRuntimeDirectories({ isPackaged, userDataPath, projectRoot }) {
  if (isPackaged) {
    return {
      logs: path.join(userDataPath, 'logs'),
      data: path.join(userDataPath, 'data'),
    }
  }

  return {
    logs: path.join(projectRoot, 'runtime', 'logs'),
    data: path.join(projectRoot, 'backend', 'data'),
  }
}

module.exports = { getPythonExecutable, getRuntimeDirectories, rendererUrl }
