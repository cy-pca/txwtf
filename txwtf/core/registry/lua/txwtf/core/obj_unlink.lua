function txwtf.core.obj_unlink(key_list, mod_time)
   -- detach the object addressed by the key_list
   -- from it's parent, making it a root itself

   local key_list_len = txwtf.core.tablelength(key_list)
   if key_list_len == 0 then
      -- nothing to unlink the root from
      return false
   end

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      return false
   end

   local obj_data = txwtf.core.getobj(obj_id, 1)
   local obj = txwtf.core.zip(obj_data[1], obj_data[2])
   local prefix = txwtf.child_prefix
   local parent_id = obj.parent_id

   -- remove child from parent
   redis.call("hdel", parent_id, prefix..obj.name)

   -- remove child from parent list
   -- TODO: investigate the following... somehow this breaks things
   -- when not using a list
   -- local parent_list_id = parent_id.."::list"
   -- if redis.call("exists", parent_list_id) == 0 then
   --    if txwtf.core.is_index(obj.name) then
   -- 	 redis.call(
   -- 	    "lset", parent_list_id,
   -- 	    tonumber(obj.name, 10), txwtf.NIL)
   --    end
   -- end

   -- remove child's reference to parent
   redis.call("hdel", obj_id, "parent_id")

   -- update mod time for both
   redis.call("hset", parent_id, "modify_time", mod_time)
   redis.call("hset", obj_id, "modify_time", mod_time)

   return true
end
