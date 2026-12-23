-- JPEG header utilities only: no pixel decoding, resizing or entropy validation.
-- Lightroom's export pipeline is responsible for resizing the actual image.
local Jpeg = {}
local SOF = {
    [0xC0] = true, [0xC1] = true, [0xC2] = true, [0xC3] = true,
    [0xC5] = true, [0xC6] = true, [0xC7] = true,
    [0xC9] = true, [0xCA] = true, [0xCB] = true,
    [0xCD] = true, [0xCE] = true, [0xCF] = true,
}

local function fail(message, pos)
    error('JPEG: ' .. message .. (pos and (' at byte ' .. pos) or ''), 0)
end

local function uint16(bytes, pos)
    local high, low = bytes:byte(pos, pos + 1)
    return high * 256 + low
end

-- Parse markers only outside entropy-coded data. Every length includes its own
-- two bytes, and is checked before any payload access. Fill FF bytes are retained.
local function reader(bytes)
    if type(bytes) ~= 'string' then fail('expected a byte string') end
    if bytes:sub(1, 2) ~= '\255\216' then fail('missing SOI signature', 1) end
    local pos, size = 3, #bytes
    return function()
        local start = pos
        if pos > size then fail('truncated header; missing SOS or EOI marker', pos) end
        if bytes:byte(pos) ~= 255 then fail('expected marker prefix FF', pos) end
        repeat pos = pos + 1 until bytes:byte(pos) ~= 255
        local marker = bytes:byte(pos)
        if not marker then fail('truncated marker', start) end
        pos = pos + 1
        if marker == 0 then fail('unexpected stuffed byte outside scan data', start) end
        if marker == 0xD8 then fail('unexpected second SOI marker', start) end
        if marker >= 0xD0 and marker <= 0xD7 then fail('restart marker outside scan data', start) end
        local segment = { marker = marker, start = start }
        if marker == 0x01 or marker == 0xD9 then
            segment.finish = pos - 1 -- TEM and EOI have no length field.
            return segment
        end
        if marker < 0xC0 then fail(string.format('reserved marker FF%02X', marker), start) end
        if pos + 1 > size then fail('truncated segment length', pos) end
        local length = uint16(bytes, pos)
        if length < 2 then fail('invalid segment length (must be at least 2)', pos) end
        local finish = pos + length - 1
        if finish > size then
            fail(string.format('truncated FF%02X segment (declared length %d)', marker, length), start)
        end
        segment.data, segment.length, segment.finish = pos + 2, length, finish
        pos = finish + 1
        return segment
    end
end

local function frameDimensions(bytes, segment)
    if segment.length < 8 then fail('SOF header is too short', segment.start) end
    local pos = segment.data
    local precision = bytes:byte(pos)
    local height, width = uint16(bytes, pos + 1), uint16(bytes, pos + 3)
    local components = bytes:byte(pos + 5)
    if components == 0 or segment.length ~= 8 + 3 * components then
        fail('invalid SOF component count or length', segment.start)
    end
    if precision == 0 or precision > 16 then fail('invalid SOF sample precision', pos) end
    if width == 0 then fail('SOF width must be positive', pos + 3) end
    if height == 0 then fail('zero SOF height (DNL) is not supported', pos + 1) end
    return width, height
end

local function checkScanHeader(bytes, segment)
    if segment.length < 6 then fail('SOS header is too short', segment.start) end
    local components = bytes:byte(segment.data)
    if components < 1 or components > 4 or segment.length ~= 6 + 2 * components then
        fail('invalid SOS component count or length', segment.start)
    end
end

function Jpeg.dimensions(bytes)
    local nextSegment = reader(bytes)
    while true do
        local segment = nextSegment()
        if SOF[segment.marker] then return frameDimensions(bytes, segment) end
        if segment.marker == 0xDA then
            checkScanHeader(bytes, segment)
            fail('no supported SOF frame before SOS', segment.start)
        end
        if segment.marker == 0xD9 then fail('no supported SOF frame before EOI', segment.start) end
    end
end

function Jpeg.stripMetadata(bytes)
    local nextSegment = reader(bytes)
    local result = {bytes:sub(1, 2)}
    while true do
        local segment = nextSegment()
        local marker = segment.marker
        if SOF[marker] then frameDimensions(bytes, segment) end
        if marker == 0xDA then
            checkScanHeader(bytes, segment)
            -- Do not interpret stuffed FF bytes, restart markers, or later scans.
            -- The entire suffix (including SOS and EOI) stays byte-for-byte intact.
            result[#result + 1] = bytes:sub(segment.start)
            return table.concat(result)
        elseif marker == 0xD9 then
            -- Header-only streams are useful to callers inspecting synthetic data.
            result[#result + 1] = bytes:sub(segment.start)
            return table.concat(result)
        elseif marker ~= 0xE1 and marker ~= 0xED and marker ~= 0xFE then
            -- Remove all APP1 (EXIF/XMP), APP13 (IPTC) and COM segments, including
            -- unknown payload variants; retain APP2 ICC and all other segments.
            result[#result + 1] = bytes:sub(segment.start, segment.finish)
        end
    end
end

return Jpeg
