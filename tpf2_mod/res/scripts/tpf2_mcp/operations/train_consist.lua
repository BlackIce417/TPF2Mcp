-- Consist reads and native config builders; native objects stay in the simulation state.
local common = require "tpf2_mcp/collectors/common"
local json = require "tpf2_mcp/codecs/json"
local M = {}

local function seq(v) return common.sequence_values(v) end
local function field(v,k) return common.field(v,k) end
local function integer(v) return type(v)=="number" and v>=0 and v<=2147483647 and v%1==0 end
local function component(id, kind)
    local errors={}
    return common.safe_get_component(id,kind,errors)
end
local function digest(value)
    local text=json.encode(value)
    local a,b=5381,52711
    for i=1,#text do
        local byte=string.byte(text,i)
        a=(a*33+byte)%4294967291
        b=(b*65599+byte)%4294967279
    end
    return string.format("%08x%08x",a,b)
end
local function model(id) return require("tpf2_mcp/operations/vehicle_catalog").model(id) end
local function groups(config,count)
    local result=seq(field(config,"vehicleGroups"))
    if #result==0 then for i=1,count do result[i]=1 end end
    local total=0
    for _,size in ipairs(result) do
        if not integer(size) or size==0 then return nil end
        total=total+size
    end
    return total==count and result or nil
end
local function structure(config)
    local parts=seq(field(config,"vehicles")); local result={}
    for _,entry in ipairs(parts) do
        local p=field(entry,"part")
        if p==nil or not integer(field(p,"modelId")) or type(field(p,"reversed"))~="boolean" then
            return nil,"CONFIG_PART_UNREADABLE"
        end
        result[#result+1]={field(p,"modelId"),field(p,"reversed"),seq(field(p,"loadConfig"))}
    end
    local grouping=groups(config,#parts)
    if grouping==nil or #parts==0 then return nil,"INVALID_VEHICLE_GROUPS" end
    return {result,grouping}
end

function M.read(vehicle_id)
    local v=component(vehicle_id,"TRANSPORT_VEHICLE")
    if v==nil or field(v,"carrier")~=1 then return nil,"RAIL_TRAIN_NOT_FOUND" end
    local config=field(v,"transportVehicleConfig")
    local shape,error_value=structure(config)
    if shape==nil then return nil,error_value end
    local units={}
    for i,entry in ipairs(shape[1]) do
        local info=model(entry[1]) or {}
        units[#units+1]={part_index=i-1,model_id=entry[1],reversed=entry[2],load_config=entry[3],
            model_file=info.model_file,powered=info.powered,top_speed_mps=info.top_speed_mps}
    end
    local mp=component(vehicle_id,"MOVE_PATH")
    local speed=field(field(mp,"dyn"),"speed")
    local stopped=field(v,"state")==0 or (type(speed)=="number" and math.abs(speed)<0.01)
    return {vehicle_id=vehicle_id,display_name=common.name_from_component(component(vehicle_id,"NAME")),
        line_id=common.entity_id(field(v,"line")),carrier=1,raw_state=field(v,"state"),
        actual_speed_mps=speed,can_edit=stopped,signature=digest(shape),units=units,
        vehicle_groups=shape[2],part_count=#units}
end

local function assign_seq(target, field_name, values)
    local direct_ok = pcall(function() target[field_name] = values end)
    if direct_ok and #seq(field(target, field_name)) == #values then
        return
    end
    local container = field(target, field_name)
    if container == nil then
        target[field_name] = values
        return
    end
    for i, item in ipairs(values) do
        container[i] = item
    end
end

local function clone(entry)
    local part=api.type.VehiclePart.new()
    for _,key in ipairs({"modelId","reversed","color","logo"}) do
        local value=field(field(entry,"part"),key)
        if value~=nil then part[key]=value end
    end
    local load_cfg = field(field(entry,"part"),"loadConfig")
    local load_vals = load_cfg~=nil and seq(load_cfg) or {}
    if load_cfg~=nil then assign_seq(part,"loadConfig",load_vals) end
    local result=api.type.TransportVehiclePart.new()
    result.part=part
    for _,key in ipairs({"purchaseTime","maintenanceState","targetMaintenanceState"}) do
        local value=field(entry,key)
        if value~=nil then result[key]=value end
    end
    local auto_cfg = field(entry,"autoLoadConfig")
    local auto_vals = auto_cfg~=nil and seq(auto_cfg) or {}
    if #auto_vals~=#load_vals then
        auto_vals={};for i=1,#load_vals do auto_vals[i]=1 end
    end
    if #auto_vals>0 or auto_cfg~=nil then assign_seq(result,"autoLoadConfig",auto_vals) end
    return result
end

-- Shared builders only construct native objects; they never send commands.
M.assign_seq=assign_seq
M.clone_part=clone
M.structure=structure
M.digest=digest
M.component=component
function M.config(entries,grouping)
    if #entries<1 or #entries>512 then error("INVALID_CONSIST_SIZE") end
    local powered=false
    for _,entry in ipairs(entries) do
        local info=require("tpf2_mcp/operations/vehicle_catalog").model(field(field(entry,"part"),"modelId"))
        if not info then error("NOT_A_RAIL_MODEL") end
        powered=powered or info.powered
    end
    if not powered then error("CANNOT_LEAVE_UNPOWERED_TRAIN") end
    local result=api.type.TransportVehicleConfig.new()
    assign_seq(result,"vehicles",entries)
    assign_seq(result,"vehicleGroups",grouping)
    local shape=assert(structure(result))
    local expected={}
    for _,entry in ipairs(entries) do
        local p=entry.part
        local lc=seq(p.loadConfig)
        local alc=seq(entry.autoLoadConfig)
        assert(#alc==#lc,"AUTOLOAD_CONFIG_LENGTH_MISMATCH")
        for _,v in ipairs(lc) do
            assert(type(v)=="number" and v>=0,"NEGATIVE_LOAD_CONFIG_INDEX")
        end
        expected[#expected+1]={p.modelId,p.reversed,lc}
    end
    assert(json.encode(shape)==json.encode({expected,grouping}),"NATIVE_CONFIG_READBACK_MISMATCH")
    return result
end
return M
