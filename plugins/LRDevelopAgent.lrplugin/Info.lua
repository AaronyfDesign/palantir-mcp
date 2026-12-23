return {
    LrSdkVersion = 6.0,
    LrSdkMinimumVersion = 6.0,
    LrPluginName = 'Palantír Bridge',
    LrToolkitIdentifier = 'com.palantir.lrbridge',
    VERSION = {major=0, minor=2, revision=0, build=2},
    LrInitPlugin = 'BridgeInit.lua',
    LrShutdownPlugin = 'BridgeShutdown.lua',
    LrForceInitPlugin = true,
    LrExportServiceProvider = {
        title = 'Palantír Studio（独立暗房）',
        file = 'StudioExportProvider.lua',
    },
    LrLibraryMenuItems = {
        {title='在 Palantír Studio 中编辑', file='StudioMenu.lua'},
    },
    LrExportMenuItems = {
        {title='在 Palantír Studio 中编辑', file='StudioMenu.lua'},
    },
}
