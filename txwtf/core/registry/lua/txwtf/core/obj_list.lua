function txwtf.core._ensure_list_exists(key_list, mod_time, expire)
   -- if there is no object at this key_list path then create one

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      -- create a placeholder for now
      txwtf.core.obj_set(key_list, txwtf.NIL, mod_time, expire)
      obj_id = txwtf.core.obj_id(key_list)
   end
   
   if not txwtf.core._obj_has_list(key_list) then
     txwtf.core._obj_move_to_list(key_list, mod_time)
   end
end

function txwtf.core.obj_lpush(key_list, values, mod_time, expire)
   -- lpushes the list of values to the list referenced by key_list.
   -- Elements of values can be scalar or a collapsed dict.

   txwtf.core._ensure_list_exists(key_list, mod_time, expire)
   
   local obj_id = txwtf.core.obj_id(key_list)

   -- create a new object for each value and collect
   -- the new object ids
   local new_objs = {}
   local val_len = txwtf.core.tablelength(values)
   for i=1, val_len do
      -- build the sub key with this index
      local obj_idx = tostring(val_len-i)  -- zero based and reverse order
      local sub_key_list = {}
      for j=1, txwtf.core.tablelength(key_list) do
	 table.insert(sub_key_list, key_list[j])
      end
      table.insert(sub_key_list, obj_idx)

      -- create new object to hold the value
      local new_obj_id = txwtf.core.obj_id_from_keylist(
	 sub_key_list, mod_time)
      redis.call(
	 "hmset", new_obj_id,
	 "id", new_obj_id,
	 "user", 0,
	 "group", 0,
	 "parent_id", obj_id,
	 "name", obj_idx,
	 "create_time", mod_time,
	 "modify_time", mod_time)
      
      local val = values[i]
      if type(val) == "table" then
	 -- collapsed_dict_value
	 txwtf.core.set_all_values(
	    val, mod_time, expire, new_obj_id)
      else
	 redis.call("hset", new_obj_id, "value", val)
      end

      table.insert(new_objs, new_obj_id)
   end

   -- finally, push the new objects
   local list_key = obj_id.."::list"
   redis.call("lpush", list_key, unpack(new_objs))
end
