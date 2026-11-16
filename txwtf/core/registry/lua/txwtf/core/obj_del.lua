function txwtf.core.obj_del(key_list, mod_time)
   -- Delete the object referenced by the key list.
   -- Does not delete children, leaving them unlinked to the root.
   -- Instead, children have their parent_id removed making them
   -- roots of their own.

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      return -1
   end

   local prefix = txwtf.child_prefix
   local obj_data = txwtf.core.getobj(obj_id, 1)
   if obj_data == nil then
      return -1
   end
   local obj_keys = obj_data[1]
   local obj_vals = obj_data[2]
   local obj = txwtf.core.zip(obj_keys, obj_vals)
   local parent_id = nil
   if txwtf.core.has_key(obj, "parent_id") then
      parent_id = obj.parent_id
   end
   local obj_cnt = 1

   -- unlink children
   -- check object list first
   local list_key = obj_id.."::list"
   if redis.call("exists", list_key) == 1 then
     local num_children = redis.call("llen", list_key)
     if num_children > 0 then
       local elements = redis.call("lrange", list_key, 0, -1)
       -- Each element is an object key. Pull values from each and
       -- add to retvals. TODO: support literal values
       for i=1,num_children do
         local child_keypath = {
	   unpack(txwtf.core.object_key(elements[i]), 2) }
	 txwtf.core.obj_unlink(child_keypath, mod_time)
       end
     end
     -- delete the list itself
     redis.call("del", list_key)     
   end

   -- then, scan child keys to unlink
   for i=1,txwtf.core.tablelength(obj_keys) do
      local obj_key = obj_keys[i]
      if txwtf.core.startswith(obj_key, prefix) then
	 local child_keypath = {
	    unpack(txwtf.core.object_key(obj_vals[i]), 2) }
	 txwtf.core.obj_unlink(child_keypath, mod_time)
      end
   end

   -- unlink this if there is a parent
   txwtf.core.obj_unlink(key_list, mod_time)

   -- remove hash object fields
   local num_obj_keys = redis.call("hdel", obj_id, unpack(obj_keys))

   -- if parent has no children, delete it too
   local parent_key = {}
   if parent_id ~= nil then
      local num_parent_children = txwtf.core.num_children(parent_id)
      if num_parent_children == 0 then
	 parent_key = { unpack(txwtf.core.object_key(parent_id), 2) }
	 obj_cnt = obj_cnt + txwtf.core.obj_del(parent_key, mod_time)
      end
   end

   return obj_cnt
end
