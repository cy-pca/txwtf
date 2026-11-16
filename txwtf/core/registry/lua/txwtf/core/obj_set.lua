function txwtf.core.obj_set(key_list, value, mod_time, expire, root_id)
   -- set a new object at the location defined by
   -- the key_list with the given value.

   local expire = tonumber(expire)
   local prefix = txwtf.child_prefix
   local parent_id = root_id or txwtf.root_id
   local obj_data = txwtf.core.getobj(parent_id, 1)

   -- if the root doesn't exist, let's create it
   if obj_data == nil then
      txwtf.core.create_root_object(mod_time)
      obj_data = txwtf.core.getobj(parent_id, 1)
   end

   local obj = txwtf.core.zip(obj_data[1], obj_data[2])
   local len = txwtf.core.tablelength(key_list)
   local obj_id = parent_id

   for i=1,len do

      -- If there is a list for this object and the current
      -- subkey can be interpreted as an index within the bounds
      -- of that list, then index the list to get a child id and
      -- use that object as the child. Otherwise, try to look up
      -- a hash object key as a child and if that fails, create
      -- a new object referenced by the current hash object parent.
      local list_entry = false
      local list_key = obj_id.."::list"
      if txwtf.core.is_index(key_list[i]) and
         redis.call("exists", list_key) == 1 and
	 redis.call("llen", list_key) > 0 then
         local idx = tonumber(key_list[i], 10)
         local num_children = redis.call("llen", list_key)
         if idx < num_children then
           obj_id = redis.call("lindex", list_key, idx)
           obj_data = txwtf.core.getobj(obj_id, 1)
           if obj_data == nil then
	      -- TODO: this breaks expire- instead of returning, we
	      -- should create a new item like when we index past the list
             return nil
           end
           obj = txwtf.core.zip(obj_data[1], obj_data[2])
           list_entry = true
         end
	 -- TODO: set correct child name after they break from push/pop
      end

      if not list_entry then
        local obj_key = prefix..key_list[i]
        if txwtf.core.has_key(obj, obj_key) then
           obj_id = obj[obj_key]
           obj_data = txwtf.core.getobj(obj_id, 1)
           if obj_data == nil then
              return nil
           end
           obj = txwtf.core.zip(obj_data[1], obj_data[2])
        else
           -- use key list up to i
           local sub_key_list = {}
           for j=1,i do
              table.insert(sub_key_list, key_list[j])
           end

           obj_id = txwtf.core.obj_id_from_keylist(
              sub_key_list, mod_time)

           -- set child key in parent with this obj_id
           redis.call("hset", parent_id, obj_key, obj_id)

           -- create the rest of the object then load it
           redis.call(
              "hmset", obj_id,
              "id", obj_id,
              "user", 0,
              "group", 0,
              "parent_id", parent_id,
              "name", key_list[i],
              "create_time", mod_time,
              "modify_time", mod_time)

           obj_data = txwtf.core.getobj(obj_id, 1)
           obj = txwtf.core.zip(obj_data[1], obj_data[2])
        end
      end

      parent_id = obj_id
   end

   -- finally set the value at this node
   redis.call(
      "hmset", obj_id,
      "value", value,
      "modify_time", mod_time)

   -- set key expiry if needed
   -- TODO: sort out garbage collection for orphaned children
   if expire > 0 then
      redis.call("expire", obj_id, expire)
      local list_key = obj_id.."::list"
      if redis.call("exists", list_key) == 1 then
	 redis.call("expire", list_key, expire)
      end
   end
   return true
end
