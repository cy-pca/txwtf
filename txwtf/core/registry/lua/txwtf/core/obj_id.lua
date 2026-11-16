function txwtf.core.obj_id(key_list)
   -- Returns an object id given a key list
   local obj_ids = txwtf.core.obj_ids(key_list)
   if obj_ids == nil then
      return nil
   end
   local last_idx = txwtf.core.tablelength(obj_ids)
   
   local obj_id = obj_ids[last_idx]
   -- empty string means it doesn't exist
   if obj_id == '' then
      return nil
   end

   -- return nil if the key doesn't exist
   if redis.call("exists", obj_id) == 0 then
      return nil
   end
   
   return obj_id
end
