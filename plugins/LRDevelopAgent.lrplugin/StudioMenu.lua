local LrTasks = import('LrTasks')
local StudioLauncher = require('StudioLauncher')

LrTasks.startAsyncTask(function()
    StudioLauncher.openFromLr()
end)
