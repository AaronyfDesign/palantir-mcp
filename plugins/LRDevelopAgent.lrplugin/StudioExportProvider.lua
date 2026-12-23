-- Zero-render Lightroom Export Service Provider for Palantír Studio.
-- Enables "Right-click photo -> 导出 -> 在 Palantír Studio 中编辑" (and Option+P)
-- without creating any TIFF/JPEG/DNG copy on disk.
local StudioLauncher = require('StudioLauncher')

local M = {}

M.hideSections = {
    'exportLocation',
    'fileNaming',
    'fileSettings',
    'imageSettings',
    'outputSharpening',
    'metadata',
    'watermarking',
    'postProcessing',
}
M.allowFileFormats = {'ORIGINAL'}
M.canExportVideo = false

function M.sectionsForTopOfDialog(viewFactory)
    return {
        {
            title = 'Palantír Studio（独立暗房工作区）',
            viewFactory:static_text {
                title = '此预设不会渲染或导出任何 TIFF/JPEG 临时文件，仅直接唤起 Palantír Studio 并同步当前选中照片，所有调色均写入无损虚拟副本。',
                fill_horizontal = 1,
                width_in_chars = 52,
                height_in_lines = 3,
            },
        },
    }
end

function M.runExport(exportContext, launcher)
    -- IMPORTANT: Lightroom Classic SDK forbids calling rendition:skipRender() after
    -- exportContext:renditions() has started rendering. Iterating exportSession:renditions()
    -- BEFORE rendering starts lets us cleanly skip every rendition with zero disk output.
    local session = exportContext and exportContext.exportSession or nil
    local firstPath = nil
    local skipped = 0

    if session and type(session.renditions) == 'function' then
        for a, b in session:renditions() do
            local rendition = (type(a) == 'table' and a) or b
            if rendition then
                if firstPath == nil and rendition.photo and type(rendition.photo.getRawMetadata) == 'function' then
                    firstPath = rendition.photo:getRawMetadata('path')
                end
                if type(rendition.skipRender) == 'function' then
                    rendition:skipRender()
                end
                skipped = skipped + 1
            end
        end
    elseif exportContext and type(exportContext.renditions) == 'function' then
        for a, b in exportContext:renditions({stopIfCanceled = true}) do
            local rendition = (type(b) == 'table' and b) or a
            if rendition then
                if firstPath == nil and rendition.photo and type(rendition.photo.getRawMetadata) == 'function' then
                    firstPath = rendition.photo:getRawMetadata('path')
                end
                skipped = skipped + 1
            end
        end
    end

    local openFn = launcher or StudioLauncher.openFromLr
    openFn({photoPath = firstPath})
    return skipped, firstPath
end

function M.processRenderedPhotos(_functionContext, exportContext)
    M.runExport(exportContext)
end

return M
