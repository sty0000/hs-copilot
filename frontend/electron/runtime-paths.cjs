const path = require('path')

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

module.exports = { getRuntimeDirectories }
