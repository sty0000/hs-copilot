const path = require('path')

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

module.exports = { getPythonExecutable, getRuntimeDirectories }
