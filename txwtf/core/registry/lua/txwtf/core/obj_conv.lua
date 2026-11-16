function txwtf.core._obj_collect_indices(key_list)
  -- collect keys that can be mapped to valid indices from HASH children only
  -- (not from the list, as those are already converted)

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      return {}
   end
   
   -- Only look at hash keys, not list indices
   local obj_keys = redis.call('hkeys', obj_id)
   local child_indices = {}
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, txwtf.child_prefix) then
         local child_key = string.sub(obj_key, string.len(txwtf.child_prefix)+1, -1)
         if txwtf.core.is_index(child_key) then
            table.insert(child_indices, child_key)
         end
      end
   end

  return child_indices
end

function txwtf.core._gen_obj_keys(child_indices)
  -- given a list of child indices, return a list of
  -- hash object keys
  local obj_keys = {}
  for i=1,txwtf.core.tablelength(child_indices) do
    table.insert(
       obj_keys, txwtf.child_prefix..tostring(child_indices[i]))
  end
  return obj_keys
end

function txwtf.core._obj_collect_indices_and_values(key_list)
  -- Collect indices and object references for each
  -- valid index and returns a table
  local child_indices = txwtf.core._obj_collect_indices(key_list)
  local obj_keys = txwtf.core._gen_obj_keys(child_indices)

  local obj_vals = {}
  if txwtf.core.tablelength(obj_keys) > 0 then
     local obj_id = txwtf.core.obj_id(key_list)
     if obj_id ~= nil then
	obj_vals = redis.call('hmget', obj_id, unpack(obj_keys))
     end
  end

  local retval = {}
  for i=1,txwtf.core.tablelength(obj_keys) do
     table.insert(
	retval, string.sub(
	   obj_keys[i], string.len(txwtf.child_prefix)+1, -1))
     table.insert(retval, obj_vals[i])
  end

  return retval
end

function txwtf.core._obj_del_child_index_keys(key_list)
  -- Removes keys from the hash that map to indices
  local child_indices = txwtf.core._obj_collect_indices(key_list)
  local obj_keys = txwtf.core._gen_obj_keys(child_indices)
  if txwtf.core.tablelength(obj_keys) == 0 then
    return 0
  end
  local obj_id = txwtf.core.obj_id(key_list)
  return redis.call("hdel", obj_id, unpack(obj_keys))
end

function txwtf.core._obj_move_to_list(key_list, mod_time)
  -- Copies child keys and values into a list

  -- get the existing hash object child keys and values that map to
  -- an array/list
  local child_indices_and_values = txwtf.core._obj_collect_indices_and_values(key_list)

  -- nothing to do if no valid elements
  if txwtf.core.tablelength(child_indices_and_values) == 0 then
    return
  end

  -- Change indices to lua 1 based then find the largest index
  local child_indices_plus_one = {}
  local modified_child_indices_and_values = {}
  for i=1,txwtf.core.tablelength(child_indices_and_values),2 do
    local new_idx = child_indices_and_values[i]+1
    table.insert(child_indices_plus_one, new_idx)
    table.insert(modified_child_indices_and_values, new_idx)
    table.insert(modified_child_indices_and_values, child_indices_and_values[i+1])
  end
  local max_idx = math.max(unpack(child_indices_plus_one))

  -- list keys are the object's id with ::list appended
  local obj_id = txwtf.core.obj_id(key_list)
  local list_key = obj_id.."::list"

  -- initialize array table, meging with any existing list elements,
  -- otherwise filling with txwtf nil string
  local existing_elems = {}
  local existing_len = 0
  if redis.call("exists", list_key) == 1 then
    existing_elems = redis.call("lrange", list_key, 0, -1)
    existing_len = txwtf.core.tablelength(existing_elems)
  end
  local new_elems = {}
  for i = 1, max_idx do
    if i <= existing_len then
      table.insert(new_elems, existing_elems[i])
    else
      table.insert(new_elems, txwtf.NIL)
    end
  end

  -- initialize the new list elements
  for i=1,txwtf.core.tablelength(modified_child_indices_and_values),2 do
    local idx = modified_child_indices_and_values[i]
    local val = modified_child_indices_and_values[i+1]
    new_elems[idx] = val
  end

  -- replacing the existing list
  redis.call("del", list_key)

  -- commit the new list
  redis.call("rpush", list_key, unpack(new_elems))

  -- remove the index keys since we're now using
  -- implict keys by list index for the copied values
  txwtf.core._obj_del_child_index_keys(key_list)

  redis.call("hset", obj_id, "modify_time", mod_time)
end

function txwtf.core._obj_list(key_list, start, stop)
   -- Returns the object list if one exists for the object
   -- specified by key_list.   
   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      return {}
   end
   local list_key = obj_id.."::list"
   if redis.call("exists", list_key) == 0 then
      return {}
   end

   start = start or 0
   stop = stop or -1
   return redis.call("lrange", list_key, start, stop)
end

function txwtf.core._obj_has_list(key_list)
   -- Returns whether or not a settings object has a list.
   return txwtf.core._obj_llen(key_list) > 0
end

function txwtf.core._obj_llen(key_list)
  -- Returns the object list length if one exists for the object
  -- specified by key_list. Else returns zero.
  local obj_id = txwtf.core.obj_id(key_list)
  if obj_id == nil then
    return 0
  end
  local list_key = obj_id.."::list"
  if redis.call("exists", list_key) == 0 then
    return 0
  end
  return redis.call("llen", list_key)
end

function txwtf.core._obj_move_from_list(key_list, mod_time)
   -- copies list elements to hash object children
   local obj_list = txwtf.core._obj_list(key_list)
   local obj_len = txwtf.core.tablelength(obj_list)
   if obj_len == 0 then
      return
   end
   
   local obj_id = txwtf.core.obj_id(key_list)
   local args = {}
   
   for i=1,txwtf.core.tablelength(obj_list) do
      local child_id = obj_list[i]
      if txwtf.core.obj_get(child_id) ~= nil then
	 table.insert(
	    args, txwtf.child_prefix..tostring(i-1))
	 table.insert(args, child_id)
      end
   end

   if txwtf.core.tablelength(args) > 0 then
      redis.call("hmset", obj_id, unpack(args))
      redis.call("hset", obj_id, "modify_time", mod_time)
   end
   redis.call("del", obj_id.."::list")
   
   -- if there are no children and no value then delete this object
   if txwtf.core.num_children(obj_id) == 0 then
      if txwtf.core.obj_get(obj_id) == nil then
      	 txwtf.core.obj_del(key_list, mod_time)
      end
   end
end

-- TODO: add a function to reset child object names, used
-- when push/pops change their index.
